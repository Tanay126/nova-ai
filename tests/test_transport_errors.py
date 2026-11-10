# Synthetic data only. Every failure below an HTTP status (dropped reads/writes, protocol errors, pool timeouts, bad
# JSON) becomes a readable LLMError on every path, and the turn boundary turns anything unexpected into the plain
# failure reply: his message and the line stored hidden (decision F), no memory write, no tool_log content.
import asyncio
import json

import httpx
import pytest

from app import agent as agent_mod
from app import probe
from app.agent import FAILED_REPLY, handle_turn
from app.llm import LLMError, build_embedder, build_llm
from app.store import Store
from channels.base import IncomingMessage
from memory.learn import MemoryKeeper
from memory.store import MemoryStore
from tests.test_failed_turns import RecordingExtractor
from tests.test_gateway_addons import BACKGROUND, FALLBACK, PRIMARY, assert_addons_off, gateway_env  # noqa: F401
from tests.test_tools import NOW, RESULT_CANARY, canary_fn, make_tool
from tools.registry import Registry

ERRORS = [httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError, httpx.PoolTimeout, httpx.ConnectError,
          httpx.ReadTimeout]
KIND = {httpx.PoolTimeout: "busy", httpx.ReadTimeout: "busy"}  # every other one is "unreachable"
ASKED = "synthetic-ask-9921: anything fun this weekend?"


class Broken:
    """Fake gateway: probes pass; chat calls for models in `fail` raise `exc` (from step `from_step` on); the
    rest answer. A model answering with tools asks for `lookup` first."""

    def __init__(self, exc, fail=(PRIMARY, FALLBACK), from_step=1):
        self.exc, self.fail, self.from_step = exc, set(fail), from_step
        self.requests, self.steps = [], {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        model, tools = body.get("model"), body.get("tools") or []
        self.requests.append({"path": request.url.path, "model": model, "headers": dict(request.headers)})
        if any(t["function"]["name"] == "get_probe_value" for t in tools):
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "p", "type": "function", "function": {"name": "get_probe_value", "arguments": "{}"}}]}}]})
        if request.url.path.endswith("/embeddings") or body.get("response_format"):
            raise self.exc("synthetic transport failure", request=request)
        step = self.steps[model] = self.steps.get(model, 0) + 1
        if model in self.fail and step >= self.from_step:
            raise self.exc("synthetic transport failure", request=request)
        if tools and not any(m["role"] == "tool" for m in body["messages"]):
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "c", "type": "function", "function": {"name": "lookup", "arguments": '{"query": "x"}'}}]}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": f"Answer from {model}."}}]})

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)


def _turn(gw, store, memory=None, tools=False, monkeypatch=None):
    async def go():
        llm = build_llm(transport=gw.transport)
        if tools:
            await probe.refresh(llm)
        r = await handle_turn(IncomingMessage(channel="web", text=ASKED, received_at=NOW), llm, store, memory)
        if r.memory_task:
            await r.memory_task
        return r
    return asyncio.run(go())


def _assert_plain_failure(r, store, mem, extractor, exc):
    kind = KIND.get(exc, "unreachable")
    assert r.reply == FAILED_REPLY[kind] and isinstance(r.failed, LLMError)
    assert [(m["role"], m["hidden"]) for m in store.recent()] == [("user", 1), ("assistant", 1)]
    assert store.for_prompt() == []
    assert extractor.calls == [] and mem.active(include_sensitive=True) == [] and mem.log() == []


@pytest.mark.parametrize("exc", ERRORS, ids=lambda e: e.__name__)
def test_chat_path(gateway_env, exc):  # noqa: F811
    gw, store, mem, ext = Broken(exc), Store(":memory:"), MemoryStore(":memory:"), RecordingExtractor()
    r = _turn(gw, store, MemoryKeeper(mem, ext))
    _assert_plain_failure(r, store, mem, ext, exc)
    assert {q["model"] for q in gw.requests} >= {PRIMARY, FALLBACK}  # failed over, then gave up
    assert_addons_off(gw.requests)


@pytest.mark.parametrize("exc", ERRORS, ids=lambda e: e.__name__)
def test_tool_loop_step(gateway_env, monkeypatch, exc):  # noqa: F811
    reg = Registry()
    reg.register(make_tool(canary_fn))
    monkeypatch.setattr(agent_mod, "REGISTRY", reg)
    monkeypatch.setattr(agent_mod, "enabled_tools", lambda text: ["lookup"])
    gw = Broken(exc, from_step=2)  # step 1 asks for the tool; step 2 fails on every model
    store, mem, ext = Store(":memory:"), MemoryStore(":memory:"), RecordingExtractor()
    r = _turn(gw, store, MemoryKeeper(mem, ext), tools=True)
    _assert_plain_failure(r, store, mem, ext, exc)
    rows = store.tool_log()
    assert rows and RESULT_CANARY not in json.dumps(rows)
    assert_addons_off(gw.requests)


@pytest.mark.parametrize("exc", ERRORS, ids=lambda e: e.__name__)
def test_failover_answers_when_only_the_primary_drops(gateway_env, exc):  # noqa: F811
    gw, store = Broken(exc, fail=(PRIMARY,)), Store(":memory:")
    r = _turn(gw, store)
    assert r.reply == f"Answer from {FALLBACK}." and r.failed is None
    assert [m["hidden"] for m in store.recent()] == [0, 0]


@pytest.mark.parametrize("exc", ERRORS, ids=lambda e: e.__name__)
def test_extractor_and_embeddings_raise_llm_error(gateway_env, exc):  # noqa: F811
    gw = Broken(exc)
    with pytest.raises(LLMError):
        asyncio.run(build_llm(background=True, format="json", transport=gw.transport).chat(
            [{"role": "user", "content": "x"}]))
    with pytest.raises(LLMError):
        asyncio.run(build_embedder(transport=gw.transport).embed(["x"]))
    assert {q["model"] for q in gw.requests} >= {BACKGROUND}


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b'{"choices": [{"message": {"tool_calls": [{}]}}]}'])
def test_unreadable_replies_become_llm_errors(gateway_env, body):  # noqa: F811
    t = httpx.MockTransport(lambda r: httpx.Response(200, content=body))
    with pytest.raises(LLMError):
        asyncio.run(build_llm(fallback=False, transport=t).chat([{"role": "user", "content": "x"}]))


def test_probe_reports_a_transport_error_instead_of_raising(gateway_env):  # noqa: F811
    gw = Broken(httpx.ReadError)
    t = httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ReadError("x", request=r)))
    llm = build_llm(fallback=False, transport=t)
    asyncio.run(probe.refresh(llm, force=True))
    assert probe.capability_map(llm)[0]["tools_ok"] is False
    del gw


def test_any_unexpected_error_in_the_turn_is_the_plain_reply_not_a_500(gateway_env, monkeypatch):  # noqa: F811
    async def boom(*a, **k):
        raise RuntimeError("synthetic bug in recall")
    mem, ext = MemoryStore(":memory:"), RecordingExtractor()
    keeper = MemoryKeeper(mem, ext)
    keeper.recaller = type("R", (), {"recall": boom})()
    store = Store(":memory:")
    r = asyncio.run(handle_turn(IncomingMessage(channel="web", text=ASKED, received_at=NOW),
                                build_llm(transport=Broken(httpx.ReadError, fail=()).transport), store, keeper))
    assert r.reply == FAILED_REPLY["unreachable"] and isinstance(r.failed, LLMError)
    assert [(m["role"], m["hidden"]) for m in store.recent()] == [("user", 1), ("assistant", 1)]
    assert ext.calls == [] and mem.active(include_sensitive=True) == []


def test_web_chat_never_returns_a_raw_500(gateway_env, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.main import app, get_llm, get_memory, get_store
    store = Store(":memory:")
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_llm] = lambda: build_llm(transport=Broken(httpx.RemoteProtocolError).transport)
    app.dependency_overrides[get_memory] = lambda: MemoryKeeper(MemoryStore(":memory:"), RecordingExtractor())
    try:
        r = TestClient(app, raise_server_exceptions=False).post("/chat", json={"text": ASKED})
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200 and r.json()["reply"] == FAILED_REPLY["unreachable"]


def test_eval_runner_counts_transport_errors_as_gateway_errors(tmp_path, monkeypatch):
    from functools import partial

    from evals import record
    from tests.test_eval_record import _import_runner
    runner = _import_runner()

    class DropLLM:
        model = "fake-model"

        async def chat(self, messages, tools=None):
            raise httpx.ReadError("synthetic")  # a raw transport error from a fake: the turn boundary handles it

    monkeypatch.setattr(runner, "build_llm", lambda *a, **k: DropLLM())
    monkeypatch.setattr(runner, "record_run", partial(record.record_run, commit_id="abc1234",
                                                      results_dir=tmp_path / "results",
                                                      summary=tmp_path / "SUMMARY.md"))
    code = asyncio.run(runner.main(["thanks"], repeat=2))
    saved = json.loads(next((tmp_path / "results").iterdir()).read_text())
    assert code == 1 and saved["runs"] == [] and len(saved["errors"]["thanks"]) == 2
    assert saved["passed"] == {"thanks": False}
