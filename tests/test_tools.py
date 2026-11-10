# Synthetic data only. Sub-step 3.1: read-only registry, the 8-step loop, tool_log (redacted summaries only), the
# time/date tool and the template. Tools are disabled in chat by default (NOVA_TOOLS=0) until 3.3.
import asyncio
import importlib
import json
import sys
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict, Field

import tools as tools_pkg
import tools.registry as registry_mod
from app import agent as agent_mod
from app import config
from app.agent import handle_turn
from app.llm import FallbackLLM, LLMError, LLMReply, ToolCall, build_embedder, build_llm
from app.store import Store
from app.tool_loop import MAX_STEPS, STEP_LIMIT_REPLY, run_loop
from channels.base import IncomingMessage
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import MemoryStore
from tests.test_gateway_addons import (BACKGROUND, EMBED, FALLBACK, PRIMARY, assert_addons_off,  # noqa: F401
                                       gateway_env)
from tests.test_telemetry import exporter
from tools.registry import (Registry, RegistryError, Tool, ToolContext, ToolError, redact_args, run_tool)

TZ = ZoneInfo("America/Phoenix")
NOW = datetime(2026, 11, 4, 16, 30, tzinfo=TZ)  # a Wednesday
CTX = ToolContext(timezone="America/Phoenix", clock=lambda: NOW)
RESULT_CANARY = "CANARY-RESULT-7f3a9c"  # a tool result that must never be stored, logged or extracted
ARG_CANARY = "CANARY-ARG-91b2e4"  # free text in tool arguments: logged only as length + hash


def run(coro):
    return asyncio.run(coro)


class Q(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., min_length=1)


def make_tool(fn, name="lookup", timeout_s=1.0, side_effect="read", input_model=Q):
    return Tool(name, "Look something up (test tool).", input_model, fn, side_effect, timeout_s)


async def canary_fn(inp, ctx):
    return f"Result for you: {RESULT_CANARY}"


# --- registry ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("side_effect", ["reversible", "irreversible"])
def test_only_read_tools_register(side_effect):
    reg = Registry()
    with pytest.raises(RegistryError, match="only read tools"):
        reg.register(make_tool(canary_fn, side_effect=side_effect))
    assert reg.names() == []


@pytest.mark.parametrize("bad", [dict(name="Bad Name"), dict(timeout_s=0), dict(timeout_s=120),
                                 dict(side_effect="write")])
def test_registry_refuses_bad_definitions(bad):
    t = make_tool(canary_fn)
    with pytest.raises(RegistryError):
        Registry().register(Tool(**{**t.__dict__, **bad}))


def test_registry_refuses_duplicates_and_builds_schemas():
    reg = Registry()
    reg.register(make_tool(canary_fn))
    with pytest.raises(RegistryError, match="already registered"):
        reg.register(make_tool(canary_fn))
    (schema,) = reg.schemas()
    assert schema["type"] == "function" and schema["function"]["name"] == "lookup"
    assert schema["function"]["parameters"]["required"] == ["query"]
    assert schema["function"]["parameters"]["additionalProperties"] is False


def test_tools_are_disabled_by_default_and_only_time_now_exists(monkeypatch):
    assert config.Settings.model_fields["nova_tools"].default is False
    monkeypatch.setenv("NOVA_TOOLS", "0")
    config.get_settings.cache_clear()
    assert tools_pkg.enabled_tools("what time is it?") == []
    monkeypatch.setenv("NOVA_TOOLS", "1")
    config.get_settings.cache_clear()
    assert tools_pkg.enabled_tools("what time is it?") == ["time_now"]
    assert tools_pkg.enabled_tools("thanks man") == []  # the pre-check: no trigger, no tools
    config.get_settings.cache_clear()
    assert all(registry_mod.REGISTRY.get(n).side_effect == "read" for n in registry_mod.REGISTRY.names())


def test_template_works_in_a_throwaway_registry(monkeypatch):
    reg = Registry()
    monkeypatch.setattr(registry_mod, "REGISTRY", reg)
    sys.modules.pop("tools._template", None)
    tmpl = importlib.import_module("tools._template")
    sys.modules.pop("tools._template", None)
    assert reg.names() == ["example_tool"] and reg.get("example_tool").side_effect == "read"
    out = run(run_tool(reg, "example_tool", {"query": "hello"}, CTX))
    assert out.ok and out.text.startswith("Found:")
    assert "example_tool" not in tools_pkg.TOOL_MODULES and tmpl.__name__ not in tools_pkg.TOOL_MODULES


# --- time/date tool ----------------------------------------------------------------------------------------------

def test_time_now_answers_in_his_timezone():
    tools_pkg.load_tools()
    out = run(run_tool(registry_mod.REGISTRY, "time_now", {}, CTX))
    assert out.ok, out.text
    assert out.text == ("Now: Wednesday 4 November 2026, 4:30 PM (America/Phoenix). "
                        "This week: Monday 2 November to Sunday 8 November 2026.")
    assert run(run_tool(registry_mod.REGISTRY, "time_now", {"tz": "UTC"}, CTX)).error == "invalid_args"


# --- running a tool: timeouts and errors are readable lines ------------------------------------------------------

def test_timeout_retries_once_then_returns_a_readable_error():
    calls = []

    async def slow(inp, ctx):
        calls.append(1)
        await asyncio.sleep(5)

    reg = Registry()
    reg.register(make_tool(slow, timeout_s=0.05))
    out = run(run_tool(reg, "lookup", {"query": "x"}, CTX))
    assert (out.ok, out.error, out.attempts, len(calls)) == (False, "timeout", 2, 2)
    assert out.text == "lookup didn't answer within 0.05s; nothing was changed."


def test_transient_tool_error_is_retried_once():
    calls = []

    async def flaky(inp, ctx):
        calls.append(1)
        if len(calls) == 1:
            raise ToolError("Busy.", transient=True)
        return "ok now"

    reg = Registry()
    reg.register(make_tool(flaky))
    out = run(run_tool(reg, "lookup", {"query": "x"}, CTX))
    assert out.ok and out.text == "ok now" and out.attempts == 2


@pytest.mark.parametrize("raised, error, text", [
    (ToolError("Calendar timed out; nothing was changed."), "tool_error", "Calendar timed out; nothing was changed."),
    (KeyError("secret-ish detail"), "exception", "lookup failed (KeyError); nothing was changed."),
])
def test_tool_failures_become_one_readable_line(raised, error, text):
    async def boom(inp, ctx):
        raise raised

    reg = Registry()
    reg.register(make_tool(boom))
    out = run(run_tool(reg, "lookup", {"query": "x"}, CTX))
    assert (out.ok, out.error, out.text, out.attempts) == (False, error, text, 1)


@pytest.mark.parametrize("name, args, error", [
    ("nope", {}, "unknown_tool"),
    ("lookup", {}, "invalid_args"),
    ("lookup", {"query": "x", "extra": 1}, "invalid_args"),
    ("lookup", {"_unparsed": "{not json"}, "invalid_args"),
])
def test_bad_calls_are_readable_and_run_nothing(name, args, error):
    ran = []

    async def fn(inp, ctx):
        ran.append(1)
        return "x"

    reg = Registry()
    reg.register(make_tool(fn))
    out = run(run_tool(reg, name, args, CTX))
    assert not out.ok and out.error == error and not ran
    assert "nothing was run" in out.text or "no tool called" in out.text


def test_a_tool_not_offered_this_turn_is_unknown():
    reg = Registry()
    reg.register(make_tool(canary_fn))
    out = run(run_tool(reg, "lookup", {"query": "x"}, CTX, allowed=[]))
    assert out.error == "unknown_tool"


def test_redaction_keeps_dates_numbers_enums_and_hashes_free_text():
    class Inp(BaseModel):
        query: str
        day: str
        limit: int
        kind: Literal["events", "tasks"]
        tags: list[str] = []

    r = redact_args(Inp(query=ARG_CANARY, day="2026-11-05", limit=3, kind="events", tags=["a", "b"]))
    assert r["day"] == "2026-11-05" and r["limit"] == 3 and r["kind"] == "events" and r["tags"] == "<list n=2>"
    assert r["query"].startswith(f"<text len={len(ARG_CANARY)} h=") and ARG_CANARY not in json.dumps(r)
    assert redact_args(Inp(query=ARG_CANARY, day="x", limit=1, kind="tasks")) ["query"] == r["query"]  # stable


# --- the loop ----------------------------------------------------------------------------------------------------

class ScriptedLLM:
    """Returns scripted replies; records the messages and tools it was given."""

    def __init__(self, replies, provider="fake", model="fake-1"):
        self.replies, self.calls, self.provider, self.model = list(replies), [], provider, model

    async def chat(self, messages, tools=None):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": tools})
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, Exception):
            raise r
        return r


def ask(name="lookup", args=None, i=0):
    return LLMReply(tool_calls=[ToolCall(f"call_{i}", name, args if args is not None else {"query": "again"})],
                    input_tokens=10, output_tokens=2, provider="fake", model="fake-1")


def test_max_steps_stops_at_8_and_never_makes_a_9th_call():
    reg = Registry()
    ran = []

    async def again(inp, ctx):
        ran.append(1)
        return "try once more"

    reg.register(make_tool(again))
    llm = ScriptedLLM([ask()])  # always asks for another tool call
    logged = []
    res = run(run_loop(llm, [{"role": "user", "content": "hi"}], reg, ["lookup"], CTX,
                       lambda step, o: logged.append(step), capable=always))
    assert len(llm.calls) == MAX_STEPS == 8  # step 9 never runs
    assert len(ran) == 7 and logged == [1, 2, 3, 4, 5, 6, 7]  # the 8th call's tool request isn't run
    assert res.stopped_at_limit and res.reply.text == STEP_LIMIT_REPLY and res.steps == 8
    assert res.reply.input_tokens == 80  # summed over every call


def test_loop_feeds_results_back_and_keeps_the_callers_messages_unchanged():
    reg = Registry()
    reg.register(make_tool(canary_fn))
    final = LLMReply(text="Done.", input_tokens=5, output_tokens=1, provider="fake", model="fake-1")
    llm = ScriptedLLM([ask(args={"query": ARG_CANARY}), final])
    messages = [{"role": "user", "content": "look it up"}]
    res = run(run_loop(llm, messages, reg, ["lookup"], CTX, lambda s, o: None, capable=always))
    assert res.reply.text == "Done." and res.steps == 2 and res.tool_calls == 1
    second = llm.calls[1]["messages"]
    assert [m["role"] for m in second] == ["user", "assistant", "tool"]
    assert RESULT_CANARY in second[2]["content"] and second[2]["tool_call_id"] == "call_0"
    assert messages == [{"role": "user", "content": "look it up"}]  # tool traffic never leaks out of the loop
    assert llm.calls[0]["tools"][0]["function"]["name"] == "lookup"


async def always(model):
    return True


def test_a_model_whose_probe_failed_is_never_given_tools():
    reg = Registry()
    reg.register(make_tool(canary_fn))
    primary = ScriptedLLM([LLMError("primary down")])
    local = ScriptedLLM([LLMReply(text="Plain answer.", provider="ollama", model="llama3.1:8b")],
                        provider="ollama", model="llama3.1:8b")

    async def only_primary(m):
        return m is primary
    res = run(run_loop(FallbackLLM(primary, local), [{"role": "user", "content": "hi"}], reg, ["lookup"], CTX,
                       lambda s, o: None, capable=only_primary))
    assert res.reply.text == "Plain answer." and local.calls[0]["tools"] is None
    assert primary.calls[0]["tools"] is not None and res.tools_disabled == "every tool-capable model failed"


# --- whole turns through the recording gateway -------------------------------------------------------------------

class ToolGateway:
    """Recording gateway that scripts tool calls. `script[model]` is a list of steps: "tool" (ask for the canary
    tool), "fail" (HTTP 500) or "answer"."""

    def __init__(self, script):
        self.script = {m: list(s) for m, s in script.items()}
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        model = body.get("model")
        self.requests.append({"path": request.url.path, "model": model, "headers": dict(request.headers),
                              "content": request.content, "tools": body.get("tools")})
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": i, "embedding": [1.0, 0.0, 0.0]}
                                                      for i in range(len(body["input"]))]})
        if body.get("response_format"):  # the extractor
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"ops": []})}}]})
        if any(t["function"]["name"] == "get_probe_value" for t in body.get("tools") or []):
            self.requests[-1]["probe"] = True  # the 3.2 tool-call probe: answer it well-formed
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "p1", "type": "function", "function": {"name": "get_probe_value", "arguments": "{}"}}]}}]})
        step = self.script[model].pop(0) if self.script.get(model) else "answer"
        if step == "fail":
            return httpx.Response(500, text="model server error")
        if step == "tool":
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "lookup", "arguments": json.dumps({"query": ARG_CANARY})}}]}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Done."}}],
                                         "usage": {"prompt_tokens": 7, "completion_tokens": 1}})

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)


@pytest.fixture
def tools_on(gateway_env, monkeypatch):  # noqa: F811
    reg = Registry()
    reg.register(make_tool(canary_fn))
    monkeypatch.setattr(agent_mod, "REGISTRY", reg)
    monkeypatch.setattr(agent_mod, "enabled_tools", lambda text: ["lookup"])
    return reg


def _turn(gw, with_memory=True):
    store = Store(":memory:")
    keeper = None
    if with_memory:
        mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
        keeper = MemoryKeeper(mem, build_llm(background=True, options={"temperature": 0}, format="json",
                                             transport=gw.transport),
                              Recaller(mem, build_embedder(transport=gw.transport)))

    async def go():
        r = await handle_turn(IncomingMessage(channel="web", text="look up the thing", received_at=NOW),
                              build_llm(transport=gw.transport), store, keeper)
        if r.memory_task:
            await r.memory_task
        return r
    return run(go()), store


def test_loop_requests_send_addons_off_including_failover_restart(tools_on):
    exporter.clear()
    gw = ToolGateway({PRIMARY: ["tool", "fail"], FALLBACK: ["tool", "answer"]})
    r, store = _turn(gw)
    chat = [(q["model"], bool(q["tools"])) for q in gw.requests
            if q["path"].endswith("/chat/completions") and q["model"] in (PRIMARY, FALLBACK) and not q.get("probe")]
    # primary: step 1 asks for the tool, step 2 fails; the turn restarts from step 1 on glm-5-3
    assert chat == [(PRIMARY, True), (PRIMARY, True), (FALLBACK, True), (FALLBACK, True)]
    assert {q["model"] for q in gw.requests} >= {PRIMARY, FALLBACK, BACKGROUND, EMBED}
    assert_addons_off(gw.requests)  # every request the turn made: loop, failover, extractor, embeddings
    assert r.reply == "Done." and r.model == FALLBACK
    assert [(row["step"], row["tool"], row["ok"]) for row in store.tool_log()] == [(1, "lookup", 1), (1, "lookup", 1)]
    llm_span = [s for s in exporter.get_finished_spans() if s.name == "llm.chat"][0]
    assert llm_span.attributes["nova.tools.restarts"] == 1 and llm_span.attributes["nova.tools.calls"] == 2


def test_tool_log_never_holds_result_content_or_free_text_args(tools_on):
    exporter.clear()
    gw = ToolGateway({PRIMARY: ["tool", "answer"]})
    _, store = _turn(gw)
    rows = store.tool_log()
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {"id", "created_at", "trace_id", "step", "tool", "args", "ok", "error", "result_chars",
                        "latency_ms", "attempts"}  # no column for results
    dump = json.dumps(rows)
    assert RESULT_CANARY not in dump and ARG_CANARY not in dump
    assert row["result_chars"] == len(f"Result for you: {RESULT_CANARY}")
    assert json.loads(row["args"])["query"].startswith(f"<text len={len(ARG_CANARY)} h=")
    # nor in stored messages, nor on any span
    assert RESULT_CANARY not in json.dumps(store.recent()) and ARG_CANARY not in json.dumps(store.recent())
    for s in exporter.get_finished_spans():
        attrs = json.dumps(dict(s.attributes or {}))
        assert RESULT_CANARY not in attrs and ARG_CANARY not in attrs


def test_extractor_never_receives_tool_output(tools_on):
    gw = ToolGateway({PRIMARY: ["tool", "answer"]})
    _turn(gw)
    second_chat = [q for q in gw.requests if q["model"] == PRIMARY and not q.get("probe")][1]
    assert RESULT_CANARY.encode() in second_chat["content"]  # the model did get the result
    extractor = [q for q in gw.requests if q["model"] == BACKGROUND]
    embeds = [q for q in gw.requests if q["path"].endswith("/embeddings")]
    assert extractor, "the extractor ran"
    for q in extractor + embeds:
        assert RESULT_CANARY.encode() not in q["content"] and ARG_CANARY.encode() not in q["content"]
        assert b'"tool"' not in q["content"] and b"tool_calls" not in q["content"]


def test_tool_turn_stores_only_his_message_and_the_final_reply(tools_on):
    gw = ToolGateway({PRIMARY: ["tool", "answer"]})
    _, store = _turn(gw, with_memory=False)
    assert [(m["role"], m["content"]) for m in store.recent()] == [("user", "look up the thing"),
                                                                    ("assistant", "Done.")]
    # a later turn's prompt carries no tool traffic
    gw2 = ToolGateway({PRIMARY: ["answer"]})
    run(handle_turn(IncomingMessage(channel="web", text="thanks", received_at=NOW),
                    build_llm(transport=gw2.transport), store, None))
    body = [q for q in gw2.requests if q["model"] == PRIMARY][0]["content"]
    assert RESULT_CANARY.encode() not in body and b'"role":"tool"' not in body.replace(b" ", b"")


def test_with_tools_disabled_the_chat_request_has_no_tools(gateway_env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NOVA_TOOLS", "0")
    config.get_settings.cache_clear()
    gw = ToolGateway({PRIMARY: ["answer"]})
    _, store = _turn(gw, with_memory=False)
    chat = [q for q in gw.requests if q["model"] == PRIMARY]
    assert len(chat) == 1 and chat[0]["tools"] is None and store.tool_log() == []
