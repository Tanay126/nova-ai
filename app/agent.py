"""The agent loop: one incoming message in, one reply out.

Hand-written on purpose (see DECISIONS.md). With tools disabled (the default until sub-step 3.3) a turn is a
single model call, byte-identical to before Phase 3; with NOVA_TOOLS=1 it runs the bounded tool loop in
app/tool_loop.py. Every turn is one trace.
"""
import asyncio
import contextvars
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from opentelemetry.trace import Status, StatusCode

from app import context, deadline
from app.capabilities import with_capabilities
from app.config import get_settings, local_ui_enabled
from app.context import MAX_TURNS, build_messages, format_memories
from app.llm import LLM, DeadlineExceeded, LaneBUnavailable, LLMError, get_lane_b_llm
from app.store import Store
from app.telemetry import current_trace_id, tracer
from app.tool_loop import run_loop
from channels.base import IncomingMessage
from memory.learn import LearnResult, MemoryKeeper
from tools import enabled_tools
from tools.registry import REGISTRY, ToolContext

# "forget my gym stuff", "can you forget what I said about Sam"; not "I always forget my keys" or "don't forget".
FORGET_REQUEST = re.compile(r"(^|[.!?]\s+|\b(please|pls|can you|could you|just)\s+)forget\b", re.I)
# The whole message is one forget request ("forget my gym stuff", "can you forget what I said about Sam?"):
# then the reply is built in code, not by the model. Anything else in the message keeps the model reply.
ONLY_FORGET = re.compile(r"^\s*(?:(?:please|pls|can you|could you|just|nova,?)\s+)*forget\b[^.!?;\n]*[.!?]*\s*$", re.I)
ANOTHER_REQUEST = re.compile(
    r"(?:\b(?:and|then|also|but|plus)|,)\s+(?:what|how|why|when|where|who|which|can|could|would|should|will|do|does|"
    r"is|are|tell|give|help|remind|make|find|show|let|add|plan|write|suggest|recommend)\b", re.I)
LEARN_WAIT_S = 10.0  # how long a turn waits for earlier turns' learning before leaving those turns out
# Exchanges left hidden because learning failed twice (fail closed, 2026-11-10). A number only, shown on /health.
LEARNING = {"failed_hidden": 0}

# What NOVA says when a turn can't be answered (sub-step 3.2a; approved 2026-11-09). Each says what failed and
# invents nothing: no events, no results, no guesses. The reply is built from the turn's TurnChanges, so it says
# "Nothing was changed" only when that's true. His message and the failure line are kept in the database and
# /history but hidden from every later prompt; nothing is learned from a failed turn.
NOTHING_CHANGED = " Nothing was changed."
FAILED_REPLY = {
    "busy": "The model gateway is busy right now, so I couldn't answer. Nothing was changed. Try again in a minute.",
    "unreachable": "I couldn't reach the model I use to answer, so I couldn't reply. Nothing was changed. "
                   "Try again in a minute.",
    "deadline": "That took too long, so I stopped. Nothing was changed. Try again, or ask for less at once.",
    # plan section 4, degraded mode: lane-B content never goes to another model, so the turn stops here
    "lane_b": "I can't reach the model I use for your calendar and email right now, so I couldn't answer. "
              "Nothing was changed. Try again in a minute.",
}
REST_FAILED = "I couldn't answer the rest. Try again in a minute."  # after a forget that did go through
FORGET_FAILED = "I couldn't process that just now, so nothing was removed. Try again in a minute."
FORGET_FAILED_NOTE = ("He asked you to forget something, but it couldn't be processed just now, so nothing was "
                      "removed. Say so in one short line.")
MAX_LABELS = 4  # a forget reply names at most this many memories, then says "and N more"


@dataclass
class TurnChanges:
    """What this turn actually changed, recorded as it happens. A failure reply is built from it, so it never
    claims "nothing was changed" when something was. Phase 4 extends it with write actions and their state
    (done, not done, unknown)."""
    memories_changed: int = 0  # memory ops applied this turn (a forget, plus anything learned with it)
    forget_confirmation: str | None = None  # code-built confirmation, set only when a forget removed something

    @property
    def any(self) -> bool:
        return self.memories_changed > 0


def failure_reply(kind: str, changes: TurnChanges) -> str:
    """The plain line for a turn that couldn't be answered, from what the turn actually changed."""
    if changes.forget_confirmation:
        return f"{changes.forget_confirmation} {REST_FAILED}"
    text = FAILED_REPLY.get(kind, FAILED_REPLY["unreachable"])
    return text if not changes.any else text.replace(NOTHING_CHANGED, "")


@dataclass
class TurnResult:
    reply: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    trace_id: str
    memory_task: asyncio.Future | None = None  # learning from this turn; runs after the reply (before, on a forget)
    recall_ms: int = 0
    recalled: list[tuple[str, str]] = field(default_factory=list)  # (why, content); evals only, never logged
    forgot: int = 0  # memories removed by this turn's forget request
    failed: Exception | None = None  # the LLMError behind a plain failure reply (evals count it as a gateway error)


async def _learn(memory: MemoryKeeper, text: str, reply: str, message_id: int, store: Store,
                 reply_id: int | None = None, timeout_s: float | None = None) -> LearnResult:
    with tracer().start_as_current_span("memory.learn") as span:
        try:
            # memory.learn has no await after it starts writing, so a timeout here never leaves a half-applied
            # batch: either nothing was written or all of it was
            res = await asyncio.wait_for(memory.learn(text, reply, message_id), timeout_s)
        except (asyncio.TimeoutError, TimeoutError):
            res = LearnResult(skipped=["extractor timed out"])
        # counts only: memory text never goes on a span
        span.set_attributes({"nova.memory.applied": len(res.applied), "nova.memory.skipped": len(res.skipped),
                             "nova.memory.sensitive_added": res.sensitive_added,
                             "gen_ai.response.model": res.model or "none",
                             "nova.gateway.addons": res.addons or "none"})
    if res.sensitive_added or res.removed:
        # Never in a prompt again: this turn (it holds sensitive text, or a forget request naming what went),
        # and for anything forgotten or deleted, the turns it was learned from (his message and NOVA's reply).
        # Undo doesn't unhide them.
        hide = [message_id, reply_id] + store.with_replies(memory.store.source_message_ids(res.removed))
        store.hide([i for i in hide if i is not None])
    if memory.recaller and res.applied:  # embed what was just learned now, not before the next reply
        with tracer().start_as_current_span("memory.embed") as span:
            try:
                span.set_attribute("nova.memory.embedded", await memory.recaller.sync())
            except Exception as e:  # noqa: BLE001 - next turn's recall retries; never fail the learning task
                span.set_status(Status(StatusCode.ERROR, type(e).__name__))
    return res


async def _learn_and_settle(memory: MemoryKeeper, text: str, reply: str, message_id: int, store: Store,
                            reply_id: int) -> LearnResult:
    """Background learning for a turn whose message and reply were stored pending. Learning that finishes without
    hiding them unhides them; a failure is retried once, and if it fails again they stay hidden (fail closed)."""
    res = None
    for _ in range(2):
        try:
            res = await _learn(memory, text, reply, message_id, store, reply_id)
        except Exception:  # noqa: BLE001 - background work: a failure keeps the exchange hidden, never raises
            res = None
        if res is not None and not _extractor_failed(res):
            store.settle([message_id, reply_id])  # no-op for rows learning just hid (no longer pending)
            return res
    LEARNING["failed_hidden"] += 1
    return res or LearnResult(skipped=["extractor failed: learning raised"])


def _settle_after_forget(store: Store, learned: LearnResult, ids: list[int]) -> None:
    """The forget path learned before the reply existed (inside the turn's deadline, so no retry): unhide the
    exchange unless learning hid it or failed."""
    if learned.sensitive_added or learned.removed:
        store.hide(ids)  # the request is already hidden by _learn; the reply names what went
    elif _extractor_failed(learned):
        LEARNING["failed_hidden"] += 1  # fail closed: stays hidden and pending
    else:
        store.settle(ids)


def _forgotten(memory: MemoryKeeper, learned: LearnResult) -> tuple[list[str], int]:
    """What a forget request removed: short labels (at most 4 words) for non-sensitive memories, and how many
    sensitive ones, which are never named (their labels are as sensitive as their text)."""
    ids = [i for a in learned.applied if a.startswith("forget ") for i in a.split(" ", 1)[1].split(",")]
    gone = [memory.store.get(i) for i in ids]
    labels = [m.short_label for m in gone if not m.sensitive]
    return labels, sum(m.sensitive for m in gone)


def _extractor_failed(learned: LearnResult) -> bool:
    return not learned.applied and any(s.startswith(("extractor failed", "extractor timed out",
                                                     "extractor gave unreadable")) for s in learned.skipped)


def _memories(n: int) -> str:
    return f"{n} memor{'y' if n == 1 else 'ies'}"


def only_forget(text: str) -> bool:
    return bool(ONLY_FORGET.match(text)) and not ANOTHER_REQUEST.search(text)


def forget_reply(memory: MemoryKeeper, learned: LearnResult) -> tuple[str, int]:
    """The whole reply to a message that is only a forget request, built in code: a count, labels for up to
    MAX_LABELS non-sensitive memories ("and N more" beyond), a number for sensitive ones, the undo sentence only
    when the page is on, no question."""
    if _extractor_failed(learned):  # the forget wasn't processed: say that, not "nothing matched"
        return FORGET_FAILED, 0
    labels, private = _forgotten(memory, learned)
    n = len(labels) + private
    if not n:
        return "Nothing I remember matched that, so nothing was removed.", 0
    if labels:
        more = len(labels) - MAX_LABELS
        extra = (f"; and {more} more" if more > 0 else "") + \
            (f"; plus {private} private one{'s' * (private > 1)}" if private else "")
        line = f"Done, forgot {_memories(n)}: " + "; ".join(labels[:MAX_LABELS]) + extra
    else:
        line = f"Done, forgot {private} private memor{'y' if private == 1 else 'ies'}"
    undo = " You can undo this on the memory page for 7 days." if local_ui_enabled() else ""
    return line + "." + undo, n


def forget_note(memory: MemoryKeeper, learned: LearnResult) -> tuple[str, int]:
    """What a forget request removed, for this turn's prompt when the message asks for more than the forget."""
    if _extractor_failed(learned):
        return FORGET_FAILED_NOTE, 0
    labels, private = _forgotten(memory, learned)
    n = len(labels) + private
    if not n:
        return ("He asked you to forget something, but nothing you remember matched it. Say so in one short "
                "line."), 0
    what = "; ".join(labels) + (f"; plus {private} private one{'s' * (private > 1)}" if private else "")
    # Undo is only mentioned when he can reach it: the memory page is off unless NOVA_LOCAL_UI=1.
    undo = ", and that he can undo it on the memory page for 7 days" if local_ui_enabled() else ""
    return (f"Just now you forgot {_memories(n)} as he asked ({what}). "
            f"Confirm in one short line that it's gone, naming it in a few words{undo}; don't list them, "
            "no question."), n


@dataclass
class _TurnState:
    """What the turn boundary needs if something unexpected breaks the turn."""
    trace_id: str = ""
    user_msg_id: int | None = None
    changes: TurnChanges = field(default_factory=TurnChanges)
    learned: LearnResult | None = None
    forgot: int = 0


async def handle_turn(msg: IncomingMessage, llm: LLM, store: Store, memory: MemoryKeeper | None = None,
                      lane_b: LLM | None = None) -> TurnResult:
    """One turn, under the per-turn deadline (app/deadline.py): every interactive call shares it. Never raises:
    an unexpected error anywhere in the turn becomes the plain failure reply (decision F), never a raw 500.

    `lane_b` is the lane-B route (plan section 8; LANE_B_PROVIDER when not given). It gets every model call after
    lane-B content enters the turn, and the whole of a follow-up turn; nothing else ever does."""
    token = deadline.DEADLINE.set(deadline.start(get_settings().turn_deadline_s))
    state = _TurnState()
    start = time.perf_counter()
    try:
        return await _turn(msg, llm, store, memory, state, lane_b)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - the turn boundary: nothing raw reaches him
        err = e if isinstance(e, LLMError) else LLMError(f"Unexpected error in the turn ({type(e).__name__}).")
        return _failed(err, msg, store, state.trace_id, state.user_msg_id, state.learned, state.forgot,
                       state.changes, int((time.perf_counter() - start) * 1000))
    finally:
        deadline.DEADLINE.reset(token)


async def _turn(msg: IncomingMessage, llm: LLM, store: Store, memory: MemoryKeeper | None,
                state: _TurnState, lane_b: LLM | None = None) -> TurnResult:
    with tracer().start_as_current_span("nova.turn") as turn:
        trace_id = state.trace_id = current_trace_id()
        # the turn right after one that read lane-B content is its follow-up: it starts in lane B (decision 10)
        follow_trace = store.follow_up_trace()
        turn.set_attributes({"nova.channel": msg.channel, "nova.input_chars": len(msg.text),
                             "nova.lane.follow_up": follow_trace is not None})

        history = await _history(store, memory, follow_trace)
        # hidden and pending until this turn's learning finishes (or right after the reply, with no learning)
        user_msg_id = state.user_msg_id = store.add_pending("user", msg.text, msg.channel, trace_id=trace_id,
                                                            lane="A")  # he typed it: lane A (rule c)

        # A forget runs before the reply, so the reply can confirm what actually went (and recall can't bring it back).
        learned, note, fixed = None, None, None
        if memory and FORGET_REQUEST.search(msg.text):
            learned = await _learn(memory, msg.text, "(not replied yet)", user_msg_id, store,
                                   timeout_s=max(0.0, deadline.left() or 0.0))  # inside the turn's time
            if only_forget(msg.text):  # nothing else asked: the confirmation is built in code, no model call
                fixed, forgot = forget_reply(memory, learned)
            else:
                note, forgot = forget_note(memory, learned)
        else:
            forgot = 0
        changes = state.changes
        state.learned, state.forgot = learned, forgot
        if learned is not None:
            changes.memories_changed = len(learned.applied)
            if forgot and fixed is None:  # the model reply will confirm it; kept in case the reply fails
                changes.forget_confirmation = forget_reply(memory, learned)[0]
        if fixed is not None:
            turn.set_attribute("nova.reply", "forget-confirmation")
            reply_id = store.add_pending("assistant", fixed, msg.channel, trace_id=trace_id, provider="nova",
                                         model="forget-confirmation", input_tokens=0, output_tokens=0, latency_ms=0)
            _settle_after_forget(store, learned, [user_msg_id, reply_id])  # it names what went: hidden, if anything
            return TurnResult(fixed, "nova", "forget-confirmation", 0, 0, 0, trace_id, _done(learned),
                              forgot=forgot)

        recalled, recall_ms = None, 0
        if memory and memory.recaller:
            with tracer().start_as_current_span("memory.recall") as span:
                start = time.perf_counter()
                # a follow-up turn makes no embedding call (rule c): recall falls back to core, due, entity, recency
                recalled = await memory.recaller.recall(msg.text, _local(msg.received_at),
                                                        embed=follow_trace is None)
                recall_ms = int((time.perf_counter() - start) * 1000)
                # counts only: memory text never goes on a span
                span.set_attributes({f"nova.recall.{why}": n for why, n in
                                     Counter(r.why for r in recalled.items).items()} |
                                    {"nova.recall.fallback": recalled.embedding_error is not None,
                                     "nova.latency_ms": recall_ms})

        with tracer().start_as_current_span("context.build") as span:
            messages = build_messages(msg.text, history,
                                      memories=format_memories(recalled.memories) if recalled else None, note=note)
            span.set_attributes({"nova.history_messages": len(history),
                                 "nova.prompt_chars": sum(len(m["content"]) for m in messages)})

        with tracer().start_as_current_span("llm.chat") as span:
            start = time.perf_counter()
            # none unless NOVA_TOOLS=1 and a tool's trigger matches his current message (pre-check); else exactly
            # a tools-off turn
            names = enabled_tools(msg.text)
            span.set_attribute("nova.tools.precheck", "fired" if names else "no")
            # a model that gets tools is told what it can and can't see; without tools the prompt is unchanged
            tool_messages = with_capabilities(messages, names, get_settings().timezone) if names else None
            if names and tool_messages is None:
                span.set_attribute("nova.tools.refused", "capability statement couldn't be built")
                names = []
            # a follow-up turn's prompt already holds lane-B content: every call goes to the lane-B route only
            route = (lane_b or get_lane_b_llm()) if follow_trace else llm
            turn_lane, fetched = ("B" if follow_trace else "A"), False
            try:
                if names:
                    loop = await run_loop(route, messages, REGISTRY, names, _tool_context(trace_id),
                                          lane_b=lane_b or get_lane_b_llm(), typed=msg.text,
                                          tool_messages=tool_messages,
                                          log=lambda step, o: store.log_tool(
                                              trace_id=trace_id, step=step, tool=o.tool, args=o.args, ok=o.ok,
                                              error=o.error, result_chars=o.result_chars,
                                              latency_ms=o.latency_ms, attempts=o.attempts))
                    reply = loop.reply
                    if loop.lane == "B":
                        turn_lane, fetched = "B", loop.lane_b_fetched
                    span.set_attributes({"nova.tools.offered": len(names), "nova.tools.steps": loop.steps,
                                         "nova.tools.calls": loop.tool_calls,
                                         "nova.tools.stopped_at_limit": loop.stopped_at_limit,
                                         "nova.tools.restarts": loop.restarts,
                                         "nova.tools.disabled": loop.tools_disabled or "no"})
                else:
                    reply = await route.chat(messages)
            except LLMError as e:  # he gets a plain line saying what failed and what (if anything) changed
                if follow_trace and not isinstance(e, (DeadlineExceeded, LaneBUnavailable)):
                    e = LaneBUnavailable(str(e))  # the lane-B route failed; nothing else is tried
                span.set_status(Status(StatusCode.ERROR, str(e)))
                turn.set_status(Status(StatusCode.ERROR, f"llm failed: {e.kind}"))
                turn.set_attribute("nova.reply", f"failed-{e.kind}")
                return _failed(e, msg, store, trace_id, user_msg_id, learned, forgot, changes,
                               int((time.perf_counter() - start) * 1000))
            latency_ms = int((time.perf_counter() - start) * 1000)
            span.set_attributes({
                "gen_ai.system": reply.provider, "gen_ai.request.model": reply.model,
                # which model answered (after any fallback) and the add-ons the gateway says acted: metadata only
                "gen_ai.response.model": reply.model, "nova.gateway.addons": reply.addons or "none",
                "gen_ai.usage.input_tokens": reply.input_tokens,
                "gen_ai.usage.output_tokens": reply.output_tokens,
                "nova.latency_ms": latency_ms, "nova.output_chars": len(reply.text),
                "nova.lane": turn_lane,
            })
        turn.set_attribute("nova.lane", turn_lane)  # lanes and counts only on spans (rule e)

        reply_id = store.add_pending("assistant", reply.text, msg.channel, trace_id=trace_id,
                                     provider=reply.provider, model=reply.model, input_tokens=reply.input_tokens,
                                     output_tokens=reply.output_tokens, latency_ms=latency_ms, lane=turn_lane,
                                     lane_b_fetched=int(fetched))
        if learned is not None:  # learned before the reply existed, so settle or hide the exchange here
            _settle_after_forget(store, learned, [user_msg_id, reply_id])
            task = _done(learned)
        elif memory and turn_lane == "A":
            # learning is background work: it runs outside the turn's deadline, then unhides the exchange
            task = asyncio.create_task(
                _learn_and_settle(memory, msg.text, reply.text, user_msg_id, store, reply_id),
                context=_without_deadline())
        else:  # no learning: evals, or a lane-B turn (rule b, nothing is learned from it); settled now
            store.settle([user_msg_id, reply_id])
            task = None
        if memory and task is not None and not task.done():
            memory.inflight[task] = (user_msg_id, reply_id)
        return TurnResult(reply.text, reply.provider, reply.model,
                          reply.input_tokens, reply.output_tokens, latency_ms, trace_id, task, recall_ms,
                          [(r.why, r.memory.content) for r in recalled.items] if recalled else [], forgot)


async def _history(store: Store, memory: MemoryKeeper | None, follow_trace: str | None = None) -> list[dict]:
    """Recent turns for the prompt. Earlier turns' learning may still hide some of them (sensitive, or a forget),
    so wait up to LEARN_WAIT_S for it. Fail closed: a turn whose learning still hasn't finished is left out of
    this prompt (not hidden; it comes back once its learning is done). Learning that errored counts as finished:
    the extractor stored nothing from it, so there is nothing to hide."""
    skip: set[int] = set()
    if memory and memory.inflight:
        running = [t for t in memory.inflight if not t.done()]
        if running:
            left = deadline.left()
            await asyncio.wait(running, timeout=LEARN_WAIT_S if left is None else max(0.0, min(LEARN_WAIT_S, left)))
        for t, ids in list(memory.inflight.items()):
            if t.done():
                del memory.inflight[t]
                if not t.cancelled():
                    t.exception()  # retrieved here, so an error doesn't surface later as an unhandled-task warning
            else:
                skip.update(ids)
    rows = store.for_prompt(MAX_TURNS + len(skip), follow_up_trace=follow_trace)  # lane-B rows: follow-up only
    return [m for m in rows if m["id"] not in skip][-MAX_TURNS:]


def _failed(e: Exception, msg: IncomingMessage, store: Store, trace_id: str, user_msg_id: int | None,
            learned: LearnResult | None, forgot: int, changes: TurnChanges, latency_ms: int) -> TurnResult:
    """The turn couldn't be answered: a plain line built from what actually changed (a forget that already ran
    stays done and is confirmed). His message and the line stay in the database and /history but are hidden from
    every later prompt, so an unanswered message is never resent; nothing is learned from it."""
    kind = getattr(e, "kind", "unreachable")
    text = failure_reply(kind, changes)
    try:
        reply_id = store.add("assistant", text, msg.channel, trace_id=trace_id, provider="nova",
                             model=f"failed-{kind}", input_tokens=0, output_tokens=0, latency_ms=latency_ms)
        store.hide([i for i in (user_msg_id, reply_id) if i is not None])
    except Exception:  # noqa: BLE001 - the store itself is failing: he still gets the plain line, never a 500
        pass
    return TurnResult(text, "nova", f"failed-{kind}", 0, 0, latency_ms, trace_id,
                      _done(learned) if learned is not None else None, forgot=forgot, failed=e)


def _without_deadline() -> contextvars.Context:
    ctx = contextvars.copy_context()
    ctx.run(deadline.DEADLINE.set, None)
    return ctx


def _done(learned: LearnResult) -> asyncio.Future:
    task = asyncio.get_running_loop().create_future()
    task.set_result(learned)
    return task


def _tool_context(trace_id: str) -> ToolContext:
    """What a tool may know: his timezone and a clock. Never the message text or memories."""
    tz = get_settings().timezone
    # the same clock as the prompt's "Right now" (app/context.py), so a frozen clock in tests freezes both
    return ToolContext(timezone=tz, clock=lambda: context.datetime.now(ZoneInfo(tz)), trace_id=trace_id)


def _local(t: datetime) -> datetime:
    """Recall compares due dates in his timezone; a naive time from a channel is taken as his."""
    tz = ZoneInfo(get_settings().timezone)
    return t.replace(tzinfo=tz) if t.tzinfo is None else t.astimezone(tz)
