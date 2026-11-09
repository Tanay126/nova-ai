"""The bounded tool loop for one chat turn (Phase 3, sub-step 3.1). Used only when tools are enabled.

- At most MAX_STEPS model calls per turn (one step = one model call; tool calls in the same response run in that
  step). If the 8th call still asks for a tool, the loop stops and says so; a 9th call never happens.
- Tool calls and results live only in this function's message list: never saved to `messages`, never resent in a
  later turn, never shown to the extractor (it sees his message and the final reply only).
- Each call is logged to tool_log as a redacted summary (tools/registry.py). Results are never logged.
- The loop doesn't switch models mid-turn: if a model fails partway, the whole turn restarts from step 1 on the
  next model in the fallback chain, so one turn never mixes two models' tool formats.
- The whole turn runs under the per-turn deadline (app/deadline.py): each model and tool call gets at most the time
  left, and when it runs out no further call or restart is made (DeadlineExceeded).
- A model gets tools only if its tool-call probe passed (app/probe.py, sub-step 3.2). If the primary can't call
  tools, the turn goes to the next model in the chain that can. If none can, tools are disabled for this turn: the
  chain answers the original messages without tools and the result says why. Models that can't call tools still
  answer without tools if every tool-capable model fails.
"""
import json
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from opentelemetry.trace import Status, StatusCode

from app import probe
from app.llm import LLM, DeadlineExceeded, LLMError, LLMReply, combined
from app.telemetry import tracer
from tools.registry import Registry, ToolContext, ToolOutcome, run_tool

MAX_STEPS = 8
STEP_LIMIT_REPLY = ("I couldn't finish that within my step limit, so I stopped there. Nothing was changed. "
                    "Try asking for less at once.")


@dataclass
class LoopResult:
    reply: LLMReply  # the final reply; tokens summed over every model call this turn
    steps: int = 0  # model calls on the model that answered
    tool_calls: int = 0  # tool calls run this turn, across restarts
    stopped_at_limit: bool = False
    restarts: int = 0
    tools_disabled: str = ""  # why this turn ran without tools, if it did
    outcomes: list[ToolOutcome] = field(default_factory=list, repr=False)  # tests only; never logged as is


NO_TOOL_MODEL = "no chat model passed the tool-call probe"


async def run_loop(llm: LLM, messages: list[dict], registry: Registry, names: list[str], ctx: ToolContext,
                   log: Callable[[int, ToolOutcome], None],
                   capable: Callable[[LLM], Awaitable[bool]] = probe.can_call_tools,
                   tool_messages: list[dict] | None = None) -> LoopResult:
    """Answer `messages`, letting a model that passed the probe call the tools in `names`. A model that gets tools
    is sent `tool_messages` (the prompt with the capability statement, app/capabilities.py) if given; a model
    answering without tools gets `messages` unchanged. Raises LLMError only if every model in the chain fails."""
    chain = probe.chain_of(llm)
    schemas = registry.schemas(names)
    totals = {"in": 0, "out": 0, "tools": 0}
    outcomes: list[ToolOutcome] = []
    errors, plain, tried = [], [], 0
    for model in chain:
        if not await capable(model):  # unprobed-and-failing or failed probe: no tools for this model
            plain.append(model)
            continue
        try:
            return await _one_model(model, tool_messages or messages, registry, names, schemas, ctx, log, totals,
                                    outcomes, tried)
        except DeadlineExceeded:
            raise  # out of time: no restart on another model
        except LLMError as e:
            errors.append(e)
            tried += 1
    if not tried:  # nobody can call tools: tools are off for this turn, and the answer is exactly a tools-off call
        reply = await llm.chat(messages)
        res = _result(reply, _add(totals, reply), 1, False, 0, outcomes)
        res.tools_disabled = NO_TOOL_MODEL
        return res
    for model in plain:  # every tool-capable model failed: answer without tools
        try:
            reply = await model.chat(messages)
        except DeadlineExceeded:
            raise
        except LLMError as e:
            errors.append(e)
            continue
        res = _result(reply, _add(totals, reply), 1, False, tried, outcomes)
        res.tools_disabled = "every tool-capable model failed"
        return res
    raise combined(errors)


def _add(totals: dict, reply: LLMReply) -> dict:
    totals["in"] += reply.input_tokens
    totals["out"] += reply.output_tokens
    return totals


async def _one_model(model: LLM, messages, registry, names, schemas, ctx, log, totals, outcomes,
                     attempt) -> LoopResult:
    convo = list(messages)  # this turn only; the caller's list is never changed
    reply = LLMReply()
    for step in range(1, MAX_STEPS + 1):
        reply = await model.chat(convo, schemas)
        totals["in"] += reply.input_tokens
        totals["out"] += reply.output_tokens
        if not reply.tool_calls:
            return _result(reply, totals, step, False, attempt, outcomes)
        if step == MAX_STEPS:
            break  # the last allowed call still wants a tool: stop without running it
        convo.append({"role": "assistant", "content": reply.text or None, "tool_calls": [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
            for c in reply.tool_calls]})
        for call in reply.tool_calls:
            with tracer().start_as_current_span("tool.call") as span:
                out = await run_tool(registry, call.name, call.arguments, ctx, allowed=names)
                # metadata only: never arguments or results
                span.set_attributes({"nova.tool.name": out.tool, "nova.tool.ok": out.ok,
                                     "nova.tool.error": out.error or "none", "nova.tool.step": step,
                                     "nova.tool.result_chars": out.result_chars, "nova.latency_ms": out.latency_ms,
                                     "nova.tool.attempts": out.attempts})
                if not out.ok:
                    span.set_status(Status(StatusCode.ERROR, out.error))
            log(step, out)
            outcomes.append(out)
            totals["tools"] += 1
            convo.append({"role": "tool", "tool_call_id": call.id, "content": out.text})
    stopped = LLMReply(text=STEP_LIMIT_REPLY, provider=reply.provider, model=reply.model, addons=reply.addons)
    return _result(stopped, totals, MAX_STEPS, True, attempt, outcomes)


def _result(reply: LLMReply, totals: dict, steps: int, stopped: bool, attempt: int,
            outcomes: list[ToolOutcome]) -> LoopResult:
    final = LLMReply(text=reply.text, input_tokens=totals["in"], output_tokens=totals["out"], provider=reply.provider, model=reply.model, addons=reply.addons)
    return LoopResult(final, steps, totals["tools"], stopped, attempt, outcomes)

