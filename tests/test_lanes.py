# Synthetic data only. Sub-step 3.5: lanes (plan section 8). A canary token in a synthetic lane-B tool result (a
# stand-in for the 3.6 calendar and mail fixtures) is followed through every request NOVA makes, recorded per host:
# the lane-A gateway (chat, fallback, extractor, embeddings) at gateway.test and the lane-B route, a fake Ollama at
# laneb.test. Rules: (a) chat, (b) extractor, (c) recall embedding, (d) history window, (e) logs and action log.
import asyncio
import io
import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict

from app import agent as agent_mod
from app import capabilities, probe
from app.agent import FAILED_REPLY, handle_turn
from app.config import get_settings
from app.llm import LaneBUnavailable, OllamaLLM, UnavailableLLM, _ollama_messages, build_embedder, build_lane_b_llm, build_llm
from app.store import Store
from channels.base import IncomingMessage
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import MemoryStore
from tests.test_gateway_addons import BACKGROUND, EMBED, FALLBACK, PRIMARY, gateway_env  # noqa: F401 (fixture)
from tests.test_telemetry import exporter
from tools.registry import Registry, Tool

CANARY = "CANARY-LANEB-5c8e21"  # synthetic lane-B content: an event title that must stay in lane B
EVENT = f"Fri 14 Nov, 9:00-10:00 AM: Design crit ({CANARY})"
LANE_B_REPLY = f"Friday you have the design crit at 9 ({CANARY})."
FOLLOW_UP_REPLY = "Thursday looks clear in what I read."
SENSITIVE = "His cousin Theo is in rehab in Tucson."  # synthetic sensitive memory: never in any body
NOW = datetime(2026, 11, 11, 9, 0, tzinfo=ZoneInfo("America/Phoenix"))
LANE_B_HOST, LANE_B_MODEL = "laneb.test", "lane-b-local"


class NoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def fixture_events(inp, ctx):
    return EVENT


class Recorder:
    """One transport for every host. Records host, path, model and body bytes; scripted answers per host."""

    def __init__(self, primary_fails=False, lane_b_down=False):
        self.requests, self.primary_fails, self.lane_b_down = [], primary_fails, lane_b_down

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        tools = [t["function"]["name"] for t in body.get("tools") or []]
        self.requests.append({"host": request.url.host, "path": request.url.path, "model": body.get("model"),
                              "content": request.content.decode(), "body": body, "tools": tools})
        probe_req = "get_probe_value" in tools
        if request.url.host == LANE_B_HOST:
            if self.lane_b_down:
                raise httpx.ConnectError("lane-B endpoint down")
            if probe_req:
                return httpx.Response(200, json={"message": {"content": "", "tool_calls": [
                    {"function": {"name": "get_probe_value", "arguments": {}}}]}})
            seen_tool = any(m["role"] == "tool" for m in body["messages"])
            return httpx.Response(200, json={"message": {"content": LANE_B_REPLY if seen_tool else FOLLOW_UP_REPLY}})
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": i, "embedding": [1.0, 0.0, 0.0]}
                                                      for i in range(len(body["input"]))]})
        if probe_req:
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "p", "type": "function", "function": {"name": "get_probe_value", "arguments": "{}"}}]}}]})
        if body.get("response_format"):  # the extractor
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"ops": []})}}]})
        if self.primary_fails and body.get("model") == PRIMARY:
            return httpx.Response(500, text="model server error")
        if any(m["role"] == "tool" for m in body["messages"]):  # lane-B content on lane A: must never happen
            return httpx.Response(200, json={"choices": [{"message": {"content": "LEAKED TO LANE A"}}]})
        if tools:
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "fixture_events", "arguments": "{}"}}]}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Sure."}}]})

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)

    def lane_a(self, since=0):
        return [r for r in self.requests[since:] if r["host"] != LANE_B_HOST]

    def lane_b(self, since=0):
        return [r for r in self.requests[since:] if r["host"] == LANE_B_HOST and "get_probe_value" not in r["tools"]]

    def chat_a(self, since=0):
        return [r for r in self.lane_a(since) if r["path"].endswith("/chat/completions")
                and "get_probe_value" not in r["tools"] and not r["body"].get("response_format")]

    def extractor(self, since=0):
        return [r for r in self.lane_a(since) if r["body"].get("response_format")]

    def embeddings(self, since=0):
        return [r for r in self.lane_a(since) if r["path"].endswith("/embeddings")]


@pytest.fixture
def lanes(gateway_env, monkeypatch):  # noqa: F811
    reg = Registry()
    reg.register(Tool("fixture_events", "Read synthetic calendar events (test tool).", NoInput, fixture_events,
                      lane="B", triggers=(r"\bcalendar\b",)))
    monkeypatch.setattr(agent_mod, "REGISTRY", reg)
    monkeypatch.setattr(agent_mod, "enabled_tools", lambda text: ["fixture_events"] if "calendar" in text else [])
    monkeypatch.setitem(capabilities.CAPABILITIES, "fixture_events",
                        lambda tz: capabilities.Capability("synthetic events, through your fixture_events tool",
                                                           covers=("calendar",)))
    return reg


class Session:
    """One conversation: a store, a memory keeper on the recorded gateway, and the lane-B route."""

    def __init__(self, rec: Recorder, lane_b=None):
        self.rec, self.store = rec, Store(":memory:")
        self.mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
        self.mem.add("preference", "Prefers morning workouts.", source="stated", actor="test")
        self.mem.add("person", SENSITIVE, source="stated", actor="test", sensitive=True)
        self.keeper = MemoryKeeper(self.mem, build_llm(background=True, options={"temperature": 0}, format="json",
                                                       transport=rec.transport),
                                   Recaller(self.mem, build_embedder(transport=rec.transport)))
        self.llm = build_llm(transport=rec.transport)
        self.lane_b = lane_b or OllamaLLM(f"http://{LANE_B_HOST}:11434", LANE_B_MODEL, 20.0,
                                          transport=rec.transport, interactive=True)
        self.marks = []

    def turn(self, text):
        self.marks.append(len(self.rec.requests))

        async def go():
            if len(self.marks) == 1:
                await probe.refresh(self.llm)
                self.marks[0] = len(self.rec.requests)  # the probes aren't part of the turn
            r = await handle_turn(IncomingMessage(channel="web", text=text, received_at=NOW), self.llm, self.store,
                                  self.keeper, self.lane_b)
            if r.memory_task:
                await r.memory_task
            return r
        return asyncio.run(go())

    def since(self, i):
        return self.marks[i]


def no_canary(reqs):
    return all(CANARY not in r["content"] and LANE_B_REPLY not in r["content"] for r in reqs)


# --- (a) chat model ----------------------------------------------------------------------------------------------

def test_a_canary_reaches_only_the_lane_b_route(lanes):
    s = Session(Recorder())
    r = s.turn("what's on my calendar friday?")
    assert r.reply == LANE_B_REPLY and r.model == LANE_B_MODEL
    chat_a = s.rec.chat_a(s.since(0))
    assert [bool(q["tools"]) for q in chat_a] == [True]  # step 1 (the decision to call the tool) is lane A
    assert no_canary(s.rec.lane_a(s.since(0)))  # zero lane-A bodies: chat, extractor, embeddings
    lane_b = s.rec.lane_b(s.since(0))
    assert len(lane_b) == 1 and CANARY in lane_b[0]["content"]
    sent = lane_b[0]["body"]["messages"]  # Ollama gets tool-call arguments as an object
    assert [m for m in sent if m.get("tool_calls")][0]["tool_calls"][0]["function"]["arguments"] == {}
    rows = s.store.recent(10)
    assert [(m["role"], m["lane"], m["lane_b_fetched"]) for m in rows] == [("user", "A", 0), ("assistant", "B", 1)]


def test_a_fallback_chain_restart_never_carries_the_canary(lanes):
    s = Session(Recorder(primary_fails=True))
    r = s.turn("what's on my calendar friday?")
    assert r.reply == LANE_B_REPLY
    chat_a = s.rec.chat_a(s.since(0))
    assert [q["model"] for q in chat_a] == [PRIMARY, FALLBACK]  # the primary failed at step 1; restart on glm-5-3
    assert no_canary(s.rec.lane_a(s.since(0)))


@pytest.mark.parametrize("route", ["down", "paid"])
def test_a_lane_b_route_down_fails_closed(lanes, route):
    lane_b = UnavailableLLM("paid", "The paid lane-B provider has no adapter yet.") if route == "paid" else None
    s = Session(Recorder(lane_b_down=route == "down"), lane_b=lane_b)
    r = s.turn("what's on my calendar friday?")
    assert r.reply == FAILED_REPLY["lane_b"] and isinstance(r.failed, LaneBUnavailable)
    assert no_canary(s.rec.lane_a(s.since(0)))  # nothing fell back to lane A
    assert len(s.rec.chat_a(s.since(0))) == 1  # step 1 only, no restart on the fallback chain
    assert all(m["hidden"] for m in s.store.recent(10))  # the failed exchange is hidden, as every failed turn
    assert s.store.follow_up_trace() is None  # and opens no follow-up window


# --- (b) extractor, (c) recall embedding, (d) history window -----------------------------------------------------

def test_b_c_d_lane_b_turn_follow_up_and_the_turn_after(lanes):
    s = Session(Recorder())
    log_before = len(s.mem.log())
    s.turn("what's on my calendar friday?")  # turn N: lane B
    # (b) nothing learned from a lane-B turn: no extractor request, no memory_log entry
    assert s.rec.extractor(s.since(0)) == [] and len(s.mem.log()) == log_before
    # (c) recall embedded his message (lane A) and stored non-sensitive memories, never tool content
    inputs = [t for r in s.rec.embeddings(s.since(0)) for t in r["body"]["input"]]
    assert "what's on my calendar friday?" in inputs and no_canary(s.rec.embeddings(s.since(0)))
    assert set(inputs) <= {"what's on my calendar friday?", "Prefers morning workouts."}

    r1 = s.turn("and Thursday?")  # turn N+1: the follow-up starts in lane B
    assert r1.reply == FOLLOW_UP_REPLY
    assert s.rec.lane_a(s.since(1)) == []  # (d) it went only to lane B: no chat, extractor or embeddings request
    follow = s.rec.lane_b(s.since(1))
    assert len(follow) == 1 and LANE_B_REPLY in follow[0]["content"]  # it saw turn N's reply
    assert SENSITIVE not in follow[0]["content"]

    r2 = s.turn("thanks. how do I turn a list into a set in python?")  # turn N+2: lane A again
    assert r2.reply == "Sure."
    assert s.rec.lane_b(s.since(2)) == []
    chat = s.rec.chat_a(s.since(2))
    assert chat and no_canary(s.rec.lane_a(s.since(2)))  # (d) neither the canary nor turn N's reply
    assert all(FOLLOW_UP_REPLY not in q["content"] for q in s.rec.lane_a(s.since(2)))  # nor N+1's
    assert "and Thursday?" in chat[0]["content"]  # his typed messages stay lane A
    assert s.rec.extractor(s.since(2))  # learning is back on a lane-A turn, and saw no lane-B text
    lanes_ = [(m["role"], m["lane"], m["lane_b_fetched"], m["hidden"]) for m in s.store.recent(10)]
    assert lanes_ == [("user", "A", 0, 0), ("assistant", "B", 1, 0), ("user", "A", 0, 0), ("assistant", "B", 0, 0),
                      ("user", "A", 0, 0), ("assistant", "A", 0, 0)]  # all kept for /history


def test_sensitive_memories_never_reach_any_body(lanes):
    s = Session(Recorder())
    for text in ("what's on my calendar friday?", "and Thursday?", "anything about Theo?"):
        s.turn(text)
    assert all(SENSITIVE not in r["content"] for r in s.rec.requests)


# --- (e) logs, spans and the action log --------------------------------------------------------------------------

def test_e_canary_is_never_logged_spanned_or_in_tool_log(lanes, caplog):
    exporter.clear()
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG)
    try:
        s = Session(Recorder())
        s.turn("what's on my calendar friday?")
        s.turn("and Thursday?")
        Session(Recorder(lane_b_down=True)).turn("what's on my calendar friday?")
    finally:
        root.removeHandler(handler)
        root.setLevel(old)
    logs = buf.getvalue() + caplog.text
    assert CANARY not in logs and LANE_B_REPLY not in logs
    spans = exporter.get_finished_spans()
    attrs = json.dumps([{k: str(v) for k, v in (sp.attributes or {}).items()} for sp in spans] +
                       [str(sp.status.description) for sp in spans])
    assert CANARY not in attrs and LANE_B_REPLY not in attrs
    turns = [sp for sp in spans if sp.name == "nova.turn"]
    assert [sp.attributes["nova.lane"] for sp in turns[:2]] == ["B", "B"]
    assert [sp.attributes["nova.lane.follow_up"] for sp in turns[:2]] == [False, True]
    log = s.store.tool_log()
    assert [(row["tool"], row["ok"]) for row in log] == [("fixture_events", 1)]
    assert CANARY not in json.dumps(log) and log[0]["result_chars"] == len(EVENT)


# --- store, route builder, adapters ------------------------------------------------------------------------------

def test_store_keeps_lane_b_out_of_lane_a_prompts():
    st = Store(":memory:")
    st.add("user", "u1", "web", trace_id="t1")
    st.add("assistant", "b1", "web", trace_id="t1", lane="B", lane_b_fetched=1)
    assert [m["content"] for m in st.for_prompt()] == ["u1"]
    assert st.follow_up_trace() == "t1"
    assert [m["content"] for m in st.for_prompt(follow_up_trace="t1")] == ["u1", "b1"]
    st.add("user", "u2", "web", trace_id="t2")
    st.add("assistant", "b2", "web", trace_id="t2", lane="B")  # a follow-up reply: lane B, fetched nothing
    assert st.follow_up_trace() is None  # the window is the next turn only
    assert [m["content"] for m in st.for_prompt()] == ["u1", "u2"]
    assert [m["content"] for m in st.recent()] == ["u1", "b1", "u2", "b2"]  # /history keeps everything
    with pytest.raises(ValueError):
        st.add("assistant", "x", "web", lane="C")


def test_a_hidden_lane_b_reply_opens_no_follow_up():
    st = Store(":memory:")
    st.add("user", "u1", "web", trace_id="t1")
    rid = st.add("assistant", "b1", "web", trace_id="t1", lane="B", lane_b_fetched=1)
    st.hide([rid])
    assert st.follow_up_trace() is None


def test_older_databases_get_the_lane_columns(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL, content TEXT NOT "
                 "NULL, channel TEXT NOT NULL, created_at TEXT NOT NULL, trace_id TEXT, provider TEXT, model TEXT, "
                 "input_tokens INTEGER, output_tokens INTEGER, latency_ms INTEGER)")
    conn.execute("INSERT INTO messages (role, content, channel, created_at) VALUES ('user', 'old', 'web', 'x')")
    conn.commit()
    conn.close()
    st = Store(path)
    assert [(m["content"], m["lane"], m["lane_b_fetched"]) for m in st.for_prompt()] == [("old", "A", 0)]


@pytest.mark.parametrize("provider", ["local", "paid"])
def test_lane_b_route_follows_lane_b_provider(monkeypatch, tmp_path, provider):
    from app import config
    monkeypatch.setenv("LANE_B_PROVIDER", provider)
    if provider == "paid":
        monkeypatch.setenv("LANE_B_BUDGET_CAP", "10")
        path = tmp_path / "DECISIONS.md"
        path.write_text(f"| 2027-02-15 | **{config.PAID_PROVIDER_MARKER}:** x | y | decided |\n")
        monkeypatch.setattr(config, "DECISIONS_PATH", path)
    get_settings.cache_clear()
    route = build_lane_b_llm()
    if provider == "local":
        assert isinstance(route, OllamaLLM) and route.base_url == get_settings().ollama_base_url and route.interactive
    else:
        assert isinstance(route, UnavailableLLM)
        with pytest.raises(LaneBUnavailable):
            asyncio.run(route.chat([{"role": "user", "content": "x"}]))


def test_lane_b_route_is_one_model_never_a_chain(monkeypatch):
    get_settings.cache_clear()
    assert not hasattr(build_lane_b_llm(), "chain")


def test_ollama_gets_tool_call_arguments_as_objects():
    msgs = [{"role": "user", "content": "x"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "1", "type": "function", "function": {"name": "t", "arguments": '{"q": "a"}'}},
                {"id": "2", "type": "function", "function": {"name": "u", "arguments": "not json"}}]},
            {"role": "tool", "tool_call_id": "1", "content": "r"}]
    out = _ollama_messages(msgs)
    assert [c["function"]["arguments"] for c in out[1]["tool_calls"]] == [{"q": "a"}, {}]
    assert out[0] is msgs[0] and out[2] is msgs[2] and msgs[1]["tool_calls"][0]["function"]["arguments"] == '{"q": "a"}'


def test_recall_without_embedding_makes_no_embedding_call():
    class Boom:
        model = "e"

        async def embed(self, texts):
            raise AssertionError("no embedding call on a lane-B follow-up")
    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    mem.add("preference", "Prefers morning workouts.", source="stated", actor="test")
    res = asyncio.run(Recaller(mem, Boom()).recall("and Thursday?", NOW, embed=False))
    assert res.embedding_error == "skipped: lane-B follow-up turn"
    assert [m.content for m in res.memories] == ["Prefers morning workouts."]


@pytest.mark.parametrize("model,think", [("qwen3:4b-q4_K_M", False), ("llama3.1:8b", None)])
def test_ollama_turns_thinking_off_for_qwen3_only(model, think):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "ok"}})
    asyncio.run(OllamaLLM("http://x.test", model, transport=httpx.MockTransport(handler)).chat(
        [{"role": "user", "content": "hi"}]))
    assert sent[0].get("think", None) is think and ("think" in sent[0]) == (think is not None)
