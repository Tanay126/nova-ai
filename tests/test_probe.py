# Synthetic data only. Sub-step 3.2: the tool-call probe. A model gets tools only if its probe passed; if none
# passes, tools are off for the turn (and the request is byte-identical to a tools-off turn); /health shows the
# capability map and is degraded, not failing, when tools are on and nothing passed.
import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import agent as agent_mod
from app import config, probe
from app.llm import FallbackLLM, LLMError, LLMReply, OllamaLLM, ToolCall, build_llm
from app.main import app, get_llm
from tests.test_gateway_addons import FALLBACK, PRIMARY, assert_addons_off, gateway_env  # noqa: F401
from tests.test_golden_prompt import GOLDEN, _chat_bodies, _turn, frozen  # noqa: F401
from tests.test_telemetry import exporter
from tests.test_tools import ToolGateway, _turn as tool_turn, canary_fn, make_tool
from tools import load_tools
from tools.registry import Registry


def run(coro):
    return asyncio.run(coro)


class FakeModel:
    def __init__(self, reply=None, error=None, model="fake-1", provider="fake", delay=0.0):
        self.reply, self.error, self.model, self.provider, self.delay = reply, error, model, provider, delay
        self.calls = []

    async def chat(self, messages, tools=None):
        self.calls.append({"messages": messages, "tools": tools})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.reply


def call(name="get_probe_value", args=None):
    return LLMReply(tool_calls=[ToolCall("c1", name, {} if args is None else args)])


GOOD = call()


# --- judging probe replies ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("reply, error, ok, reason", [
    (GOOD, None, True, ""),
    (LLMReply(text="The probe value is 42."), None, False, "no tool call in the reply"),
    (call("get_weather"), None, False, "called a tool that wasn't offered"),
    (call(args={"_unparsed": "{oops"}), None, False, "tool call arguments weren't valid JSON"),
    (call(args={"x": 1}), None, False, "tool call had arguments the tool doesn't take"),
    (None, LLMError("Model 'x' isn't on the asu gateway."), False, "request failed: Model 'x' isn't on the asu"),
    (None, RuntimeError("bug"), False, "probe error (RuntimeError)"),
])
def test_probe_judges_tool_support_and_malformed_calls(reply, error, ok, reason):
    cap = run(probe.probe_model(FakeModel(reply, error)))
    assert cap.tools_ok is ok and cap.reason.startswith(reason)


def test_probe_times_out():
    cap = run(probe.probe_model(FakeModel(GOOD, delay=1), timeout_s=0.05))
    assert not cap.tools_ok and cap.reason == "no answer within 0.05s"


def test_probe_request_is_synthetic_and_carries_the_addons_off_header(gateway_env):  # noqa: F811
    gw = ToolGateway({})
    llm = build_llm(transport=gw.transport)
    caps = run(probe.refresh(llm))
    assert [(c.model, c.tools_ok) for c in caps] == [(PRIMARY, True), (FALLBACK, True)]
    assert_addons_off(gw.requests)
    for q in gw.requests:
        body = json.loads(q["content"])
        assert body["messages"] == probe.PROBE_MESSAGES  # fixed text only: no system prompt, memories or history
        assert body["tools"] == [probe.PROBE_TOOL]


# --- caching, TTL and manual refresh ------------------------------------------------------------------------------

def test_results_are_cached_for_the_ttl_and_refresh_on_demand():
    m = FakeModel(GOOD)
    run(probe.ensure(m))
    run(probe.ensure(m))
    assert len(m.calls) == 1  # cached
    probe.CAPABILITIES[probe.key(m)].checked_at = time.monotonic() - probe.PROBE_TTL_S - 1
    run(probe.ensure(m))
    assert len(m.calls) == 2  # stale after the TTL
    run(probe.ensure(m, force=True))
    assert len(m.calls) == 3  # manual refresh


# --- who gets tools ------------------------------------------------------------------------------------------------

def test_ollama_gets_no_tools_until_its_probe_passes():
    def refuse(request):
        return httpx.Response(400, text='{"error":"llama3.1:8b does not support tools"}')

    def tools_ok(request):
        return httpx.Response(200, json={"message": {"content": "", "tool_calls": [
            {"function": {"name": "get_probe_value", "arguments": {}}}]}})

    local = OllamaLLM("http://localhost:11434", "llama3.1:8b", transport=httpx.MockTransport(refuse))
    assert run(probe.can_call_tools(local)) is False
    assert "HTTP 400" in probe.CAPABILITIES[probe.key(local)].reason
    probe.reset()
    local = OllamaLLM("http://localhost:11434", "llama3.1:8b", transport=httpx.MockTransport(tools_ok))
    assert run(probe.can_call_tools(local)) is True


class ProbeGateway(ToolGateway):
    """ToolGateway where `no_tools` models answer the probe with plain text (no tool support)."""

    def __init__(self, script, no_tools=()):
        super().__init__(script)
        self.no_tools = set(no_tools)

    def handler(self, request):
        body = json.loads(request.content)
        is_probe = any(t["function"]["name"] == "get_probe_value" for t in body.get("tools") or [])
        if is_probe and body.get("model") in self.no_tools:
            self.requests.append({"path": request.url.path, "model": body.get("model"), "probe": True,
                                  "headers": dict(request.headers), "content": request.content, "tools": True})
            return httpx.Response(200, json={"choices": [{"message": {"content": "The probe value is 7."}}]})
        return super().handler(request)


@pytest.fixture
def tools_on(gateway_env, monkeypatch):  # noqa: F811
    reg = Registry()
    reg.register(make_tool(canary_fn))
    monkeypatch.setattr(agent_mod, "REGISTRY", reg)
    monkeypatch.setattr(agent_mod, "enabled_tools", lambda text: ["lookup"])
    return reg


def _turn_requests(gw):
    return [(q["model"], bool(q["tools"])) for q in gw.requests
            if q["path"].endswith("/chat/completions") and q["model"] in (PRIMARY, FALLBACK) and not q.get("probe")]


def test_primary_without_tools_hands_the_turn_to_a_fallback_that_passed(tools_on):
    gw = ProbeGateway({FALLBACK: ["tool", "answer"]}, no_tools={PRIMARY})
    r, store = tool_turn(gw, with_memory=False)
    assert _turn_requests(gw) == [(FALLBACK, True), (FALLBACK, True)]  # the primary got no turn request at all
    assert r.model == FALLBACK and r.reply == "Done." and len(store.tool_log()) == 1
    assert_addons_off(gw.requests)


def test_no_model_passes_so_tools_are_off_for_the_turn(tools_on):
    exporter.clear()
    gw = ProbeGateway({}, no_tools={PRIMARY, FALLBACK})
    r, store = tool_turn(gw, with_memory=False)
    assert _turn_requests(gw) == [(PRIMARY, False)]
    assert store.tool_log() == [] and r.reply == "Done."
    span = [s for s in exporter.get_finished_spans() if s.name == "llm.chat"][0]
    assert span.attributes["nova.tools.disabled"] == "no chat model passed the tool-call probe"


def test_no_model_passes_turn_is_byte_identical_to_the_tools_off_golden(frozen, monkeypatch):  # noqa: F811
    """With NOVA_TOOLS=1 but no model able to call tools, the turn request equals the tools-off golden bytes."""
    monkeypatch.setattr(agent_mod, "enabled_tools", lambda text: load_tools())  # every real tool, pre-check aside
    gw, _ = run(_turn(memory=False))  # the plain Gateway answers the probe with text: every probe fails
    bodies = [b for b in _chat_bodies(gw) if b"get_probe_value" not in b]
    assert bodies == [(GOLDEN / "no_memory.request.json").read_bytes()]


# --- /health -------------------------------------------------------------------------------------------------------

@pytest.fixture
def health_with(monkeypatch):
    def setup(models, nova_tools):
        monkeypatch.setenv("TOOL_PROBE", "1")
        monkeypatch.setenv("NOVA_TOOLS", "1" if nova_tools else "0")
        config.get_settings.cache_clear()
        chain = FallbackLLM(*models)
        app.dependency_overrides[get_llm] = lambda: chain
        return TestClient(app)
    yield setup
    app.dependency_overrides.clear()


def test_health_shows_the_capability_map_without_content(health_with):
    a = FakeModel(GOOD, model="qwen35-27b", provider="asu")
    b = FakeModel(LLMReply(text="The probe value is 7."), model="glm-5-3", provider="asu")
    with health_with([a, b], nova_tools=True) as c:
        body = c.get("/health").json()
    assert body["status"] == "ok" and body["tools"]["state"] == "ok"
    rows = {m["model"]: m for m in body["tools"]["models"]}
    assert rows["qwen35-27b"]["tools_ok"] is True and rows["glm-5-3"]["tools_ok"] is False
    assert rows["glm-5-3"]["reason"] == "no tool call in the reply"
    assert isinstance(rows["qwen35-27b"]["age_s"], int) and rows["qwen35-27b"]["checked_at"]
    assert "probe value is 7" not in json.dumps(body) and "What is the probe value" not in json.dumps(body)
    assert len(a.calls) == 1  # startup probed; /health reused the fresh result


def test_health_is_degraded_when_tools_are_on_and_none_pass(health_with):
    with health_with([FakeModel(LLMReply(text="no")), FakeModel(error=LLMError("down"), model="m2")],
                     nova_tools=True) as c:
        r = c.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "degraded" and r.json()["tools"]["state"] == "degraded"


def test_health_does_not_fail_when_tools_are_off(health_with):
    with health_with([FakeModel(LLMReply(text="no"))], nova_tools=False) as c:
        r = c.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["tools"]["state"] == "off"


def test_health_manual_refresh_reprobes(health_with):
    m = FakeModel(GOOD)
    with health_with([m], nova_tools=True) as c:
        c.get("/health")
        c.get("/health?refresh_tools=1")
    assert len(m.calls) == 2  # startup, then the forced refresh
