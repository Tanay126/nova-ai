"""The agent loop: one incoming message in, one reply out.

Hand-written on purpose (see DECISIONS.md). Phase 1 is a single model call;
tool calls get a bounded loop here in Phase 3.
"""
import time
from dataclasses import dataclass

from app.context import MAX_TURNS, build_messages
from app.llm import LLM
from app.store import Store
from channels.base import IncomingMessage


@dataclass
class TurnResult:
    reply: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    trace_id: str | None = None


async def handle_turn(msg: IncomingMessage, llm: LLM, store: Store) -> TurnResult:
    history = store.recent(MAX_TURNS)
    messages = build_messages(msg.text, history)
    store.add("user", msg.text, msg.channel)

    start = time.perf_counter()
    reply = await llm.chat(messages)  # LLMError propagates; the user message is kept
    latency_ms = int((time.perf_counter() - start) * 1000)

    result = TurnResult(reply.text, reply.provider, reply.model,
                        reply.input_tokens, reply.output_tokens, latency_ms)
    store.add("assistant", reply.text, msg.channel, provider=reply.provider, model=reply.model,
              input_tokens=reply.input_tokens, output_tokens=reply.output_tokens, latency_ms=latency_ms)
    return result
