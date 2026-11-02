"""Per-turn deadline and interactive call timeouts (Phase 3, sub-step 3.2a).

A chat turn gets TURN_DEADLINE_S in total across every step: recall, each model call in the tool loop, tool calls,
retries and failover. Each interactive call gets min(its own timeout, time left). When the time is up the next
call isn't made: it raises DeadlineExceeded and the turn ends with a plain message (app/agent.py).

The deadline lives in a context variable set by the turn. Background work (the extractor, embedding what was
learned, eval judges) never runs under it: those calls aren't interactive, and the learning task is started in a
context without a deadline. `clock` and `sleep` are module attributes so tests can swap in a fake clock.
"""
import asyncio
import time
from contextvars import ContextVar
from dataclasses import dataclass

TURN_DEADLINE_S = 45.0
CHAT_CALL_TIMEOUT_S = 20.0
MIN_CALL_S = 0.5  # less time than this left: don't start the call

clock = time.monotonic
sleep = asyncio.sleep


@dataclass
class Deadline:
    end: float
    seconds: float

    def left(self) -> float:
        return self.end - clock()


DEADLINE: ContextVar[Deadline | None] = ContextVar("nova_turn_deadline", default=None)


def start(seconds: float = TURN_DEADLINE_S) -> Deadline:
    return Deadline(clock() + seconds, seconds)


def current() -> Deadline | None:
    return DEADLINE.get()


def left() -> float | None:
    d = DEADLINE.get()
    return None if d is None else d.left()


def call_timeout(own_s: float) -> float:
    """The timeout for one interactive call: its own, capped by the time left in the turn. Raises
    DeadlineExceeded (an LLMError) when too little is left to start it."""
    from app.llm import DeadlineExceeded
    d = DEADLINE.get()
    if d is None:
        return own_s
    remaining = d.left()
    if remaining < MIN_CALL_S:
        raise DeadlineExceeded(f"The turn passed its {d.seconds:g}s limit before the next call.")
    return min(own_s, remaining)
