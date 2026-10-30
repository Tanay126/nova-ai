from datetime import datetime
from zoneinfo import ZoneInfo

from app.context import MAX_TURNS, NO_PROFILE, build_messages, format_now, load_profile, system_prompt

NOW = datetime(2026, 10, 27, 9, 5, tzinfo=ZoneInfo("America/Phoenix"))


def test_now_is_human_readable():
    assert format_now(NOW) == "Tuesday 27 October 2026, 9:05 AM (America/Phoenix)"


def test_system_prompt_fills_every_placeholder():
    s = system_prompt(NOW, profile="Studies at ASU.")
    assert "Tuesday 27 October 2026" in s
    assert "Studies at ASU." in s
    assert "{" not in s


def test_braces_in_profile_are_safe():
    assert "{weird}" in system_prompt(NOW, profile="{weird}")


def test_missing_profile_falls_back(tmp_path):
    assert load_profile(tmp_path / "nope.md") == NO_PROFILE


def test_profile_loaded_from_file(tmp_path):
    p = tmp_path / "profile.md"
    p.write_text("Lives in Tempe.\n")
    assert load_profile(p) == "Lives in Tempe."


def test_messages_order_and_history_cap():
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}", "id": i} for i in range(30)]
    msgs = build_messages("hey", history, NOW, profile="x")
    assert msgs[0]["role"] == "system"
    assert msgs[-1] == {"role": "user", "content": "hey"}
    assert len(msgs) == MAX_TURNS + 2
    assert msgs[1]["content"] == "m10"
    assert set(msgs[1]) == {"role", "content"}  # storage-only fields stripped


def test_memories_formatted_one_per_line_with_guesses_and_due_dates_marked():
    from app.context import NO_MEMORIES, format_memories
    from memory.store import Memory

    def m(content, **kw):
        return Memory(id="x", type=kw.pop("type", "profile"), content=content, source=kw.pop("source", "stated"),
                      confidence=1.0, sensitive=False, status="active", **kw)

    out = format_memories([m("Lives in Lakeview."), m("Works late.", source="inferred"),
                           m("Studio review.", type="commitment", due_at="2026-10-31T10:00"),
                           m("Call Ava.", type="commitment", due_at="2026-11-02")])
    assert out.splitlines() == ["", "- Lives in Lakeview.", "- (a guess, not confirmed) Works late.",
                                "- Studio review. (due Sat 31 Oct, 10:00 AM)", "- Call Ava. (due Mon 2 Nov)"]
    assert format_memories([]) == NO_MEMORIES
    assert "- Lives in Lakeview." in system_prompt(NOW, profile="x", memories=out)
