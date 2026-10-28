"""The agent loop: one incoming message in, one reply out.

Hand-written on purpose (see DECISIONS.md). Phase 1 is a single model call;
tool calls get a bounded loop here in Phase 3. Every turn is one trace.
"""
import asyncio
import time
from dataclasses import dataclass

from opentelemetry.trace import Status, StatusCode

from app.context import MAX_TURNS, build_messages
from app.llm import LLM, LLMError
from app.store import Store
from app.telemetry import current_trace_id, tracer
from channels.base import IncomingMessage
from memory.learn import LearnResult, MemoryKeeper


@dataclass
class TurnResult:
    reply: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    trace_id: str
    memory_task: asyncio.Task | None = None  # learning from this turn; runs after the reply


async def _learn(memory: MemoryKeeper, text: str, reply: str, message_id: int) -> LearnResult:
    with tracer().start_as_current_span("memory.learn") as span:
        res = await memory.learn(text, reply, message_id)
        # counts only: memory text never goes on a span
        span.set_attributes({"nova.memory.applied": len(res.applied), "nova.memory.skipped": len(res.skipped)})
        return res


async def handle_turn(msg: IncomingMessage, llm: LLM, store: Store, memory: MemoryKeeper | None = None) -> TurnResult:
    with tracer().start_as_current_span("nova.turn") as turn:
        trace_id = current_trace_id()
        turn.set_attributes({"nova.channel": msg.channel, "nova.input_chars": len(msg.text)})

        with tracer().start_as_current_span("context.build") as span:
            history = store.recent(MAX_TURNS)
            messages = build_messages(msg.text, history)
            span.set_attributes({"nova.history_messages": len(history),
                                 "nova.prompt_chars": sum(len(m["content"]) for m in messages)})
        user_msg_id = store.add("user", msg.text, msg.channel, trace_id=trace_id)

        with tracer().start_as_current_span("llm.chat") as span:
            start = time.perf_counter()
            try:
                reply = await llm.chat(messages)
            except LLMError as e:  # the user message is kept; the caller shows the error
                span.set_status(Status(StatusCode.ERROR, str(e)))
                turn.set_status(Status(StatusCode.ERROR, "llm failed"))
                raise
            latency_ms = int((time.perf_counter() - start) * 1000)
            span.set_attributes({
                "gen_ai.system": reply.provider, "gen_ai.request.model": reply.model,
                "gen_ai.usage.input_tokens": reply.input_tokens,
                "gen_ai.usage.output_tokens": reply.output_tokens,
                "nova.latency_ms": latency_ms, "nova.output_chars": len(reply.text),
            })

        store.add("assistant", reply.text, msg.channel, trace_id=trace_id, provider=reply.provider,
                  model=reply.model, input_tokens=reply.input_tokens,
                  output_tokens=reply.output_tokens, latency_ms=latency_ms)
        task = asyncio.create_task(_learn(memory, msg.text, reply.text, user_msg_id)) if memory else None
        return TurnResult(reply.text, reply.provider, reply.model,
                          reply.input_tokens, reply.output_tokens, latency_ms, trace_id, task)
