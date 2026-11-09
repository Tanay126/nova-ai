# Synthetic data only. Sub-step 3.3: the capability statement is built in code from the tools a model is offered;
# system.md is untouched. With NOVA_TOOLS=0, or with no model passing the tool-call probe, the request is
# byte-identical to the golden files.
import asyncio
import json
from datetime import datetime

import httpx
import pytest

from app import capabilities, probe
from app.agent import handle_turn
from app.capabilities import NO_TOOLS_ACT, NO_TOOLS_REMEMBER, NO_TOOLS_SEEING, statement, with_capabilities
from app.context import PROMPT_PATH
from app.llm import build_llm
from app.store import Store
from channels.base import IncomingMessage
from memory.learn import MemoryKeeper
from memory.store import MemoryStore
from tests.test_gateway_addons import FALLBACK, PRIMARY, assert_addons_off, gateway_env  # noqa: F401
from tests.test_golden_prompt import FIXED_NOW, GOLDEN, frozen  # noqa: F401 (fixture)

ASK = "what does my week look like?"


class ToolGateway:
    """Fake gateway: probes pass for `probe_ok` models; a chat request offered tools first calls time_now, then
    answers by echoing the tool result; a request without tools answers "Sure."."""

    def __init__(self, probe_ok=(PRIMARY, FALLBACK), extractor_ops=None):
        self.requests, self.probe_ok, self.extractor_ops = [], set(probe_ok), extractor_ops or []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        model, tools = body.get("model"), body.get("tools") or []
        self.requests.append({"path": request.url.path, "model": model, "headers": dict(request.headers),
                              "content": request.content, "body": body})
        if any(t["function"]["name"] == "get_probe_value" for t in tools):
            if model not in self.probe_ok:
                return httpx.Response(200, json={"choices": [{"message": {"content": "No idea."}}]})
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "p", "type": "function", "function": {"name": "get_probe_value", "arguments": "{}"}}]}}]})
        if body.get("response_format"):  # the extractor
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(
                {"ops": self.extractor_ops})}}]})
        tool_results = [m["content"] for m in body["messages"] if m["role"] == "tool"]
        if tools and not tool_results:
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "time_now", "arguments": "{}"}}]}}]})
        text = f"Per the tool: {tool_results[-1]}" if tool_results else "Sure."
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)

    def chat(self):
        return [r for r in self.requests if r["path"].endswith("/chat/completions")
                and not any(t["function"]["name"] == "get_probe_value" for t in r["body"].get("tools") or [])
                and not r["body"].get("response_format")]


def _tools_on(monkeypatch, on=True):
    from app import config
    monkeypatch.setenv("NOVA_TOOLS", "1" if on else "0")
    config.get_settings.cache_clear()


def _turn(gw, memory=None, store=None):
    async def go():
        llm = build_llm(transport=gw.transport)
        await probe.refresh(llm)
        st = store or Store(":memory:")
        st.add("user", "I have a design crit Thursday.", "web")  # the golden turn's history
        st.add("assistant", "Good luck with it. Want to run through it Wednesday night?", "web")
        r = await handle_turn(IncomingMessage(channel="web", text=ASK, received_at=FIXED_NOW), llm, st, memory)
        if r.memory_task:
            await r.memory_task
        return r
    return asyncio.run(go())


# --- the statement ---------------------------------------------------------------------------------------------------

def test_system_md_still_holds_each_no_tools_sentence_exactly_once():
    text = PROMPT_PATH.read_text()
    for span in (NO_TOOLS_SEEING, NO_TOOLS_ACT, NO_TOOLS_REMEMBER):
        assert text.count(span) == 1, span[:40]


def test_time_now_only_says_it_can_tell_the_time_and_still_cant_see_calendar_email_or_notes():
    repl = statement(["time_now"], "America/Phoenix")
    seeing = repl[NO_TOOLS_SEEING]
    assert "the current date, day and time in his timezone (America/Phoenix)" in seeing
    assert "What you can't see yet: his calendar, email, notes, tasks, files or anything else outside this" \
        in seeing.replace("\n", " ")
    assert "no tools" not in " ".join(repl.values()).lower()
    assert repl[NO_TOOLS_REMEMBER] == "Remember: you have no calendar, email or task access yet. If you'd be guessing, don't."


def test_timezone_comes_from_config():
    assert "(Europe/Berlin)" in statement(["time_now"], "Europe/Berlin")[NO_TOOLS_SEEING]


def test_a_tool_without_capability_text_is_not_offered():
    assert statement(["time_now", "mystery_tool"], "America/Phoenix") is None
    msgs = [{"role": "system", "content": PROMPT_PATH.read_text()}, {"role": "user", "content": "hi"}]
    assert with_capabilities(msgs, ["mystery_tool"], "America/Phoenix") is None


def test_an_edited_prompt_means_no_tools_rather_than_a_contradiction():
    edited = PROMPT_PATH.read_text().replace("You have no tools in this chat yet", "You have no tools yet")
    assert with_capabilities([{"role": "system", "content": edited}], ["time_now"], "America/Phoenix") is None


# --- assembled requests ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("flag", ["0", "1-but-no-model-passes"])
def test_tools_off_or_no_capable_model_is_byte_identical_to_golden(frozen, monkeypatch, flag):  # noqa: F811
    _tools_on(monkeypatch, on=flag != "0")
    gw = ToolGateway(probe_ok=() if flag != "0" else (PRIMARY, FALLBACK))
    _turn(gw)
    bodies = [r["content"] for r in gw.chat() if r["model"] == PRIMARY]
    assert len(bodies) == 1 and "tools" not in json.loads(bodies[0])
    assert bodies[0] == (GOLDEN / "no_memory.request.json").read_bytes()
    assert_addons_off(gw.requests)


def test_tools_on_model_gets_the_statement_and_otherwise_the_same_prompt(frozen, monkeypatch):  # noqa: F811
    _tools_on(monkeypatch)
    gw = ToolGateway()
    r = _turn(gw)
    first = gw.chat()[0]["body"]
    assert [t["function"]["name"] for t in first["tools"]] == ["time_now"]
    system = first["messages"][0]["content"]
    golden = (GOLDEN / "no_memory.system.txt").read_text()
    assert "You have no tools in this chat yet" not in system
    assert "current date, day and time in his timezone (America/Phoenix)" in system
    assert "his calendar, email, notes" in system
    # the only differences are the three swapped sentences
    rebuilt = system
    for span, text in statement(["time_now"], "America/Phoenix").items():
        rebuilt = rebuilt.replace(text, span)
    assert rebuilt == golden
    assert r.reply.startswith("Per the tool: Now: Monday 2 November 2026, 9:05 AM (America/Phoenix).")
    assert_addons_off(gw.requests)


def test_tool_log_records_time_now_with_no_result_content(frozen, monkeypatch):  # noqa: F811
    _tools_on(monkeypatch)
    store = Store(":memory:")
    _turn(ToolGateway(), store=store)
    rows = store.tool_log()
    assert [(r["tool"], r["ok"]) for r in rows] == [("time_now", 1)]
    dumped = json.dumps(rows)
    assert "November" not in dumped and "2026" not in dumped.replace(rows[0].get("created_at") or "", "")
    assert [m["content"] for m in store.recent()][2] == ASK
    assert all("Now:" not in m["content"] or m["role"] == "assistant" for m in store.recent())


def test_extractor_never_sees_time_now_output(frozen, monkeypatch):  # noqa: F811
    _tools_on(monkeypatch)
    gw = ToolGateway()
    keeper = MemoryKeeper(MemoryStore(":memory:"), build_llm(background=True, format="json", transport=gw.transport))
    _turn(gw, memory=keeper)
    extractor = [r for r in gw.requests if r["body"].get("response_format")]
    assert extractor, "the extractor ran"
    tool_text = "This week: Monday 2 November to Sunday 8 November 2026."
    final_reply = [m for m in gw.chat()[-1]["body"]["messages"] if m["role"] == "tool"][0]["content"]
    assert tool_text in final_reply  # the tool really answered in the loop
    for r in extractor:
        sent = json.dumps(r["body"])
        # the extractor sees his message and the final reply only, never the tool message or call
        assert '"role": "tool"' not in sent and "tool_calls" not in sent and "time_now" not in sent
    assert_addons_off(gw.requests)


def test_a_turn_handed_to_a_model_without_tools_gets_the_unchanged_prompt(frozen, monkeypatch):  # noqa: F811
    _tools_on(monkeypatch)
    gw = ToolGateway(probe_ok=(FALLBACK,))  # the primary fails the probe; glm-5-3 gets the tools
    _turn(gw)
    by_model = {r["model"]: r["body"] for r in gw.chat()}
    assert "tools" in by_model[FALLBACK] and "time_now" in json.dumps(by_model[FALLBACK]["tools"])
    assert "You have no tools in this chat yet" not in by_model[FALLBACK]["messages"][0]["content"]
    assert PRIMARY not in by_model  # the primary isn't asked at all while a capable model answers
