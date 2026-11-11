# Synthetic data only. Sub-step 3.4: read-only notes and todos tools over a synthetic notes folder (tmp_path).
import asyncio
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import probe
from app.capabilities import NO_TOOLS_REMEMBER, NO_TOOLS_SEEING, statement
from app.config import get_settings
from tools import REGISTRY, enabled_tools, load_tools
from tests.test_gateway_addons import gateway_env  # noqa: F401 (fixture)
from tools.registry import ToolContext, run_tool

TZ = "America/Phoenix"
CTX = ToolContext(timezone=TZ, clock=lambda: datetime(2026, 11, 11, 9, 0, tzinfo=ZoneInfo(TZ)))
NOTE_CANARY = "CANARY-NOTE-4e1d77"  # synthetic note text that must never be stored, logged or extracted
NOTE_TOOLS = ["note_show", "notes_list", "notes_search", "todos_list"]

FIXTURE = {
    "groceries.md": "# Groceries\n- [ ] oat milk\n- [x] coffee beans\n- [ ] chalk for climbing\n",
    "school/cs101.md": "# CS101\nProject 2 due Friday.\n- [ ] email the TA about the rubric\n"
                       f"Office hours notes: {NOTE_CANARY}\n",
    "ideas.md": "Bike trip to Sedona in spring.\nTry the new ramen place.\n",
    ".hidden.md": "# secret hidden note\n- [ ] hidden todo\n",
    "draft.txt": "not markdown, never read\n",
}


@pytest.fixture
def notes_dir(tmp_path, monkeypatch):
    root = tmp_path / "notes"
    for name, text in FIXTURE.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    for i, name in enumerate(["ideas.md", "groceries.md", "school/cs101.md"]):  # oldest to newest
        os.utime(root / name, (1_800_000_000 + i * 86_400, 1_800_000_000 + i * 86_400))
    monkeypatch.setenv("NOTES_DIR", str(root))
    get_settings.cache_clear()
    load_tools()
    return root


def call(tool_name, **args):
    return asyncio.run(run_tool(REGISTRY, tool_name, args, CTX))


# --- registry ------------------------------------------------------------------------------------------------------

def test_note_tools_are_registered_read_only_in_lane_a():
    load_tools()
    for name in NOTE_TOOLS:
        t = REGISTRY.get(name)
        assert t is not None and t.side_effect == "read" and t.lane == "A" and t.triggers, name


def test_notes_folder_defaults_to_data_notes():
    assert get_settings().notes_dir == "data/notes"


# --- the tools -----------------------------------------------------------------------------------------------------

def test_notes_list_lists_markdown_notes_newest_first_with_titles(notes_dir):
    out = call("notes_list")
    assert out.ok
    assert out.text.splitlines()[0] == "3 notes:"
    assert [line.split(":")[0] for line in out.text.splitlines()[1:]] == \
        ["- school/cs101.md", "- groceries.md", "- ideas.md"]
    assert "CS101" in out.text and "Groceries" in out.text and "Bike trip to Sedona" in out.text
    assert "hidden" not in out.text and "draft.txt" not in out.text


def test_notes_search_returns_matching_lines_with_their_note(notes_dir):
    out = call("notes_search", query="Project DUE")
    assert out.ok and "1 matching line" in out.text
    assert "school/cs101.md, line 2: Project 2 due Friday." in out.text
    assert call("notes_search", query="sedona").text.count("ideas.md") == 1


def test_notes_search_says_when_nothing_matches(notes_dir):
    out = call("notes_search", query="quantum")
    assert out.ok and out.text == "No note mentions that (3 notes searched)."


def test_notes_search_never_reads_hidden_notes(notes_dir):
    assert "No note mentions that" in call("notes_search", query="secret").text


def test_note_show_by_listed_name_with_or_without_extension(notes_dir):
    for name in ("school/cs101.md", "school/cs101", "SCHOOL/CS101.md"):
        out = call("note_show", name=name)
        assert out.ok and out.text.startswith("school/cs101.md (edited ") and "email the TA" in out.text, name


@pytest.mark.parametrize("name", ["../outside.md", "../../.env", "/etc/hosts", ".hidden.md", "draft.txt",
                                  "school/../../outside.md", "nope.md"])
def test_note_show_never_opens_anything_outside_the_listed_notes(notes_dir, name):
    (notes_dir.parent / "outside.md").write_text("OUTSIDE-SECRET\n")
    out = call("note_show", name=name)
    assert out.ok and out.text == "There's no note with that name. Use notes_list to see the names."
    assert "OUTSIDE-SECRET" not in out.text and "hidden" not in out.text


def test_symlinks_are_never_followed(notes_dir):
    outside = notes_dir.parent / "elsewhere"
    outside.mkdir()
    (outside / "leak.md").write_text("# Leak\nSYMLINK-SECRET\n- [ ] SYMLINK-TODO\n")
    (notes_dir / "link.md").symlink_to(outside / "leak.md")
    (notes_dir / "linkdir").symlink_to(outside, target_is_directory=True)
    for out in (call("notes_list"), call("notes_search", query="symlink"), call("todos_list"),
                call("note_show", name="link.md"), call("note_show", name="linkdir/leak.md")):
        assert "SYMLINK" not in out.text and "Leak" not in out.text


def test_todos_list_shows_open_items_with_their_note(notes_dir):
    out = call("todos_list")
    assert out.ok and out.text.splitlines()[0] == "3 open to-do items:"
    assert "- email the TA about the rubric [school/cs101.md]" in out.text
    assert "- oat milk [groceries.md]" in out.text and "coffee beans" not in out.text
    assert "hidden todo" not in out.text


def test_todos_list_can_include_done_items(notes_dir):
    out = call("todos_list", include_done=True)
    assert "4 to-do items:" in out.text and "- coffee beans (done) [groceries.md]" in out.text


def test_a_missing_notes_folder_is_one_readable_line(tmp_path, monkeypatch):
    monkeypatch.setenv("NOTES_DIR", str(tmp_path / "absent"))
    get_settings.cache_clear()
    load_tools()
    for name, args in (("notes_list", {}), ("notes_search", {"query": "x"}), ("note_show", {"name": "x"}),
                       ("todos_list", {})):
        out = asyncio.run(run_tool(REGISTRY, name, args, CTX))
        assert not out.ok and out.error == "tool_error"
        assert out.text.startswith("There's no notes folder yet") and out.text.endswith("Nothing was changed.")


def test_an_empty_folder_and_a_too_large_note(notes_dir):
    for p in notes_dir.rglob("*"):
        if p.is_file():
            p.unlink()
    assert call("notes_list").text == "His notes folder has no notes."
    (notes_dir / "huge.md").write_text("- [ ] x\n" * 40_000)
    out = call("todos_list")
    assert out.text == "No open to-do items in his notes (0 notes checked).\n(1 note too large to read, skipped.)"


def test_nothing_writes_to_the_notes_folder(notes_dir):
    before = {p: (p.read_bytes(), p.stat().st_mtime) for p in notes_dir.rglob("*") if p.is_file()}
    for name, args in (("notes_list", {}), ("notes_search", {"query": "a"}), ("note_show", {"name": "ideas.md"}),
                       ("todos_list", {"include_done": True})):
        assert call(name, **args).ok
    after = {p: (p.read_bytes(), p.stat().st_mtime) for p in notes_dir.rglob("*") if p.is_file()}
    assert after == before


def test_search_text_and_note_names_are_redacted_in_the_log_summary(notes_dir):
    out = call("notes_search", query="Project due")
    assert out.args["query"].startswith("<text len=11 h=")
    assert call("note_show", name="ideas.md").args["name"].startswith("<text len=8 h=")
    assert call("todos_list", include_done=True).args == {"include_done": True}


def test_extra_arguments_are_refused(notes_dir):
    out = call("notes_list", path="/etc")
    assert not out.ok and out.error == "invalid_args"


# --- the pre-check -------------------------------------------------------------------------------------------------

def _on(monkeypatch):
    monkeypatch.setenv("NOVA_TOOLS", "1")
    get_settings.cache_clear()


@pytest.mark.parametrize("text", ["what's in my notes about cs101?", "search my notes for the ramen place",
                                  "check my notes", "is it in the notes folder?", "what did I write in my note?"])
def test_notes_questions_offer_the_notes_tools(monkeypatch, text):
    _on(monkeypatch)
    assert enabled_tools(text) == ["note_show", "notes_list", "notes_search"], text


@pytest.mark.parametrize("text", ["what's on my todo list?", "any to-dos left?", "show my todos",
                                  "what's on my to do list"])
def test_todo_questions_offer_todos_list(monkeypatch, text):
    _on(monkeypatch)
    assert enabled_tools(text) == ["todos_list"], text


@pytest.mark.parametrize("text", ["how do I turn a list into a set in python?", "I have so much to do today",
                                  "noted, thanks", "what do I do now", "ugh, 3 deadlines tomorrow",
                                  "should I just quit the gym, I keep skipping", "that's a good note to end on"])
def test_ordinary_chat_offers_no_note_tool(monkeypatch, text):
    _on(monkeypatch)
    assert not set(enabled_tools(text)) & set(NOTE_TOOLS), text


def test_tools_off_offers_nothing_even_for_a_notes_question(monkeypatch):
    monkeypatch.setenv("NOVA_TOOLS", "0")
    get_settings.cache_clear()
    assert enabled_tools("what's in my notes?") == []


# --- the capability statement --------------------------------------------------------------------------------------

def test_statement_for_the_notes_tools_says_read_only_and_drops_notes_from_cant_see():
    repl = statement(["notes_list", "notes_search", "note_show"], TZ)
    seeing = repl[NO_TOOLS_SEEING].replace("\n", " ")
    assert seeing.startswith("What you can see: his notes (read-only")
    assert "can't add, edit or delete" in seeing
    assert "What you can't see yet: his calendar, email, tasks, files or anything else outside this chat." in seeing
    assert "date, the day or the time" not in seeing  # that sentence belongs to time_now only
    assert repl[NO_TOOLS_REMEMBER] == "Remember: you have no calendar, email or task access yet. If you'd be guessing, don't."


def test_statement_for_todos_covers_tasks():
    repl = statement(["todos_list"], TZ)
    seeing = repl[NO_TOOLS_SEEING].replace("\n", " ")
    assert "the to-do items in his notes (read-only" in seeing
    assert "What you can't see yet: his calendar, email, notes, files or anything else" in seeing
    assert repl[NO_TOOLS_REMEMBER] == "Remember: you have no calendar or email access yet. If you'd be guessing, don't."


# --- end to end through a chat turn (fake gateway) -----------------------------------------------------------------

class NotesGateway:
    """Probes pass; a chat request offered tools first calls notes_search, then answers by echoing the result."""

    def __init__(self):
        self.requests = []

    def handler(self, request):
        body = json.loads(request.content) if request.content else {}
        tools = body.get("tools") or []
        self.requests.append(body)
        if any(t["function"]["name"] == "get_probe_value" for t in tools):
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "p", "type": "function", "function": {"name": "get_probe_value", "arguments": "{}"}}]}}]})
        if body.get("response_format"):
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"ops": []})}}]})
        results = [m["content"] for m in body["messages"] if m["role"] == "tool"]
        if tools and not results:
            return httpx.Response(200, json={"choices": [{"message": {"content": "", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "notes_search",
                                                              "arguments": json.dumps({"query": "office hours"})}}]}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Found it in your CS101 note."}}]})


def test_a_notes_turn_calls_the_tool_and_stores_none_of_the_note_text(notes_dir, monkeypatch, gateway_env):
    from app.agent import handle_turn
    from app.llm import build_llm
    from app.store import Store
    from channels.base import IncomingMessage

    _on(monkeypatch)
    gw = NotesGateway()

    async def go():
        llm = build_llm(transport=httpx.MockTransport(gw.handler))
        await probe.refresh(llm)
        st = Store(":memory:")
        r = await handle_turn(IncomingMessage(channel="web", text="what do my notes say about office hours?",
                                            received_at=CTX.clock()), llm, st, None)
        if r.memory_task:
            await r.memory_task
        return r, st
    r, st = asyncio.run(go())
    assert r.reply == "Found it in your CS101 note."
    offered = [t["function"]["name"] for b in gw.requests for t in (b.get("tools") or [])
               if t["function"]["name"] != "get_probe_value"]
    assert set(offered) == {"notes_list", "notes_search", "note_show"}
    tool_msgs = [m for b in gw.requests for m in b["messages"] if m["role"] == "tool"]
    assert tool_msgs and NOTE_CANARY in tool_msgs[0]["content"]  # the model saw the result ...
    log = st.tool_log()  # ... but nothing stored it: the log holds a redacted summary, the messages hold no result
    assert [(row["tool"], row["ok"]) for row in log] == [("notes_search", 1)]
    log_dump = json.dumps(log, default=str)
    assert NOTE_CANARY not in log_dump and "office hours" not in log_dump
    assert NOTE_CANARY not in json.dumps(st.recent(50), default=str)
