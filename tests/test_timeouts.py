# Synthetic data only. Sub-step 3.2a: 20 s per chat call, failover to glm-5-3, a 45 s per-turn deadline across all
# steps, 503 + Retry-After retried with backoff inside the deadline, and a plain message when time runs out. A fake
# clock and a fake slow gateway: no real sleeping. The gateway honours the client's read timeout the way httpx does
# (a call slower than its timeout is cut off at the timeout).
import asyncio
import json
import time

import httpx
import pytest

from app import agent as agent_mod
from app import deadline, probe
from app.agent import FAILED_REPLY, FORGET_FAILED, handle_turn
from app.llm import LLMReply, build_llm
from app.store import Store
from channels.base import IncomingMessage
from memory.learn import MemoryKeeper
from memory.store import MemoryStore
from tests.test_gateway_addons import FALLBACK, PRIMARY, assert_addons_off, gateway_env  # noqa: F401
from tests.test_tools import NOW, canary_fn, make_tool
from tools.registry import Registry


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(deadline, "clock", c)
    monkeypatch.setattr(deadline, "sleep", c.sleep)
    return c


class SlowGateway:
    """Each model has a script of steps: {"secs": how long the call takes, "do": "answer" | "tool" | "503",
    "retry_after": seconds}. A call slower than its read timeout is cut off at the timeout (ReadTimeout). Probe
    requests answer instantly and well-formed."""

    def __init__(self, clock: FakeClock, script: dict, default=None):
        self.clock, self.script, self.default = clock, {m: list(s) for m, s in script.items()}, default
        self.requests = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        model = body.get("model")
        if any(t["function"]["name"] == "get_probe_value" for t in body.get("tools") or []):
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "p", "type": "function", "function": {"name": "get_probe_value", "arguments": "{}"}}]}}]})
        timeout = request.extensions["timeout"]["read"]
        steps = self.script.get(model) or []
        step = steps.pop(0) if steps else (self.default or {"secs": 1, "do": "answer"})
        self.requests.append({"path": request.url.path, "model": model, "headers": dict(request.headers),
                              "start": self.clock.t, "timeout": timeout, "do": step["do"]})
        if step["secs"] > timeout:
            self.clock.t += timeout
            raise httpx.ReadTimeout("timed out", request=request)
        self.clock.t += step["secs"]
        if step["do"] == "503":
            return httpx.Response(503, headers={"Retry-After": str(step.get("retry_after", 5))},
                                  text="timed out waiting for model capacity")
        if step["do"] == "tool":
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "c", "type": "function", "function": {"name": "lookup",
                                                             "arguments": json.dumps({"query": "x"})}}]}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": f"Answer from {model}."}}]})

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)

    def calls(self, model=None):
        return [r for r in self.requests if model is None or r["model"] == model]


def turn(gw, store=None, memory=None, text="what's up?"):
    return asyncio.run(handle_turn(IncomingMessage(channel="web", text=text, received_at=NOW),
                                   build_llm(transport=gw.transport), store or Store(":memory:"), memory))


def test_a_single_slow_call_fails_over_to_glm_within_the_deadline(gateway_env, clock):  # noqa: F811
    start = clock.t
    gw = SlowGateway(clock, {PRIMARY: [{"secs": 25, "do": "answer"}]})
    r = turn(gw)
    assert [(c["model"], c["timeout"]) for c in gw.calls()] == [(PRIMARY, 20.0), (FALLBACK, 20.0)]
    assert r.reply == f"Answer from {FALLBACK}." and r.model == FALLBACK
    assert clock.t - start == 21  # 20 s cut off, then 1 s on glm-5-3
    assert_addons_off(gw.requests)


def test_eight_slow_steps_stop_at_45_seconds_with_the_plain_message(gateway_env, clock, monkeypatch):  # noqa: F811
    reg = Registry()
    reg.register(make_tool(canary_fn))
    monkeypatch.setattr(agent_mod, "REGISTRY", reg)
    monkeypatch.setattr(agent_mod, "enabled_tools", lambda text: ["lookup"])
    gw = SlowGateway(clock, {}, default={"secs": 12, "do": "tool"})  # every call takes 12 s and wants a tool
    asyncio.run(probe.refresh(build_llm(transport=gw.transport)))  # probed before the turn (instant)
    start = clock.t
    store = Store(":memory:")
    r = turn(gw, store)
    calls = gw.calls()
    # steps 1-3 end at 36 s; the 4th call gets only the 9 s left and is cut off at 45 s; nothing after that
    assert [round(c["start"] - start) for c in calls] == [0, 12, 24, 36]
    assert [c["timeout"] for c in calls] == [20.0, 20.0, 20.0, 9.0]
    assert all(c["model"] == PRIMARY for c in calls)  # no restart on glm-5-3 once time is up
    assert clock.t - start == 45
    assert r.reply == FAILED_REPLY["deadline"] == ("That took too long, so I stopped. Nothing was changed. "
                                                   "Try again, or ask for less at once.")
    assert r.model == "failed-deadline" and len(store.tool_log()) == 3
    assert_addons_off(gw.requests)


def test_503_with_retry_after_is_retried_with_backoff_inside_the_deadline(gateway_env, clock):  # noqa: F811
    gw = SlowGateway(clock, {PRIMARY: [{"secs": 1, "do": "503", "retry_after": 5},
                                       {"secs": 1, "do": "503", "retry_after": 5},
                                       {"secs": 1, "do": "answer"}]})
    r = turn(gw)
    assert clock.sleeps == [5, 10]  # Retry-After, then doubled
    assert [c["model"] for c in gw.calls()] == [PRIMARY] * 3
    assert r.reply == f"Answer from {PRIMARY}."
    assert_addons_off(gw.requests)  # every retry keeps the header


def test_no_retry_when_the_wait_would_pass_the_deadline_then_failover(gateway_env, clock):  # noqa: F811
    start = clock.t
    gw = SlowGateway(clock, {PRIMARY: [{"secs": 18, "do": "503", "retry_after": 5},
                                       {"secs": 18, "do": "503", "retry_after": 5}],
                             FALLBACK: [{"secs": 1, "do": "answer"}]})
    r = turn(gw)
    # 18 s, wait 5, 18 s (t=41): a 10 s wait won't fit in the 4 s left, so glm-5-3 gets the 4 s instead
    assert clock.sleeps == [5]
    assert [(c["model"], c["timeout"]) for c in gw.calls()] == [(PRIMARY, 20.0), (PRIMARY, 20.0), (FALLBACK, 4.0)]
    assert r.reply == f"Answer from {FALLBACK}." and clock.t - start == 42
    assert_addons_off(gw.requests)


def test_everything_busy_gives_the_busy_message(gateway_env, clock):  # noqa: F811
    gw = SlowGateway(clock, {}, default={"secs": 30, "do": "answer"})
    r = turn(gw)
    assert [(c["model"], c["timeout"]) for c in gw.calls()] == [(PRIMARY, 20.0), (FALLBACK, 20.0)]
    assert r.reply == FAILED_REPLY["busy"] == ("The model gateway is busy right now, so I couldn't answer. "
                                               "Nothing was changed. Try again in a minute.")


# --- background calls never block the reply -----------------------------------------------------------------------

class SlowExtractor:
    provider, model = "fake", "slow-extractor"

    def __init__(self, delay):
        self.delay, self.seen_deadline = delay, []

    async def chat(self, messages, tools=None):
        self.seen_deadline.append(deadline.current())
        await asyncio.sleep(self.delay)
        return LLMReply(text='{"ops": []}')


def test_slow_learning_after_the_reply_runs_outside_the_deadline_and_never_blocks(gateway_env):  # noqa: F811
    gw = SlowGateway(FakeClock(), {})
    extractor = SlowExtractor(delay=30)
    keeper = MemoryKeeper(MemoryStore(":memory:"), extractor)

    async def go():
        t0 = time.perf_counter()
        r = await handle_turn(IncomingMessage(channel="web", text="I like tea.", received_at=NOW),
                              build_llm(transport=gw.transport), Store(":memory:"), keeper)
        took = time.perf_counter() - t0
        await asyncio.sleep(0)  # let the learning task start
        pending = not r.memory_task.done()
        r.memory_task.cancel()
        return r, took, pending
    r, took, pending = asyncio.run(go())
    assert r.reply.startswith("Answer from") and took < 1 and pending
    assert extractor.seen_deadline == [None]  # background work never runs under the turn deadline


def test_a_forget_whose_extractor_is_too_slow_says_so_and_removes_nothing(gateway_env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TURN_DEADLINE_S", "0.2")
    from app import config
    config.get_settings.cache_clear()
    mem = MemoryStore(":memory:")
    mem.add("profile", "Goes to the gym.", source="stated", actor="test")
    keeper = MemoryKeeper(mem, SlowExtractor(delay=5))
    gw = SlowGateway(FakeClock(), {})
    t0 = time.perf_counter()
    r = asyncio.run(handle_turn(IncomingMessage(channel="web", text="forget my gym stuff", received_at=NOW),
                                build_llm(transport=gw.transport), Store(":memory:"), keeper))
    assert time.perf_counter() - t0 < 2
    assert r.reply == FORGET_FAILED == "I couldn't process that just now, so nothing was removed. Try again in a minute."
    assert len(mem.active()) == 1 and gw.calls() == []
