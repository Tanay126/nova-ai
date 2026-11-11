"""Conversation storage in SQLite.

One thread for every channel (see DECISIONS.md), so a chat started on the
web can continue on Telegram. Each assistant message keeps its trace id,
provider, token counts and latency for debugging and cost tracking later.

A hidden message stays in the database and /history but is never put in a
prompt again: it held text that is now sensitive (see DECISIONS.md).

Lanes (sub-step 3.5, plan section 8): every message has a `lane`. A is his typed text and replies built from lane-A
content; B is a reply on a turn that read lane-B content (calendar, email, sensitive memory), or the follow-up turn
right after one. `lane_b_fetched` marks the reply of a turn that itself brought lane-B content in. Lane-B messages
are never in a lane-A prompt: only the next turn after a fetch (the follow-up, decision 10) sees that turn's lane-B
messages, and that whole turn goes to the lane-B route. They stay in /history.

A pending message (2026-11-10) is a turn's message or reply whose learning hasn't finished: it is inserted hidden
and pending, and unhidden (settled) only once learning finishes without hiding it. If NOVA dies mid-turn, or
learning fails twice, it stays hidden (fail closed) and /history marks it pending. Startup doesn't process it.
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    role          TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content       TEXT NOT NULL,
    channel       TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    trace_id      TEXT,
    provider      TEXT,
    model         TEXT,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    latency_ms    INTEGER,
    hidden        INTEGER NOT NULL DEFAULT 0,  -- 1: kept locally, never sent to a model again
    pending       INTEGER NOT NULL DEFAULT 0   -- 1: learning not finished; hidden until it is (never in a prompt)
);
"""
# One row per tool call (Phase 3). A redacted summary only: tool name, arguments with free text replaced by length
# and keyed hash (dates, numbers and enums kept), ok or error class, result size and latency. Never the result.
TOOL_LOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    trace_id      TEXT,
    step          INTEGER NOT NULL,
    tool          TEXT NOT NULL,
    args          TEXT NOT NULL,     -- redacted JSON (tools/registry.py, redact_args)
    ok            INTEGER NOT NULL,
    error         TEXT NOT NULL DEFAULT '',  -- error class, never a message or content
    result_chars  INTEGER NOT NULL DEFAULT 0,
    latency_ms    INTEGER NOT NULL DEFAULT 0,
    attempts      INTEGER NOT NULL DEFAULT 1
);
"""
TOOL_LOG_FIELDS = ("step", "tool", "args", "ok", "error", "result_chars", "latency_ms", "attempts")
# Columns added after the first release; created on older databases at startup.
# Existing rows get the default: pending = 0, i.e. already classified.
LATER_COLUMNS = {"hidden": "INTEGER NOT NULL DEFAULT 0", "pending": "INTEGER NOT NULL DEFAULT 0",
                 "lane": "TEXT NOT NULL DEFAULT 'A'", "lane_b_fetched": "INTEGER NOT NULL DEFAULT 0"}
LANES = ("A", "B")


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.executescript(TOOL_LOG_SCHEMA)
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(messages)")}
        for col, ddl in LATER_COLUMNS.items():
            if col not in have:
                self.conn.execute(f"ALTER TABLE messages ADD COLUMN {col} {ddl}")

    def add(self, role: str, content: str, channel: str, **meta) -> int:
        if meta.get("lane", "A") not in LANES:
            raise ValueError(f"lane must be one of {LANES}")
        cols = {"role": role, "content": content, "channel": channel,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **meta}
        sql = f"INSERT INTO messages ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        with self.conn:
            return self.conn.execute(sql, list(cols.values())).lastrowid

    def recent(self, limit: int = 20) -> list[dict]:
        """The last `limit` messages, oldest first, hidden ones included (for /history)."""
        rows = self.conn.execute(
            "SELECT * FROM (SELECT * FROM messages ORDER BY id DESC LIMIT ?) ORDER BY id", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def for_prompt(self, limit: int = 20, follow_up_trace: str | None = None) -> list[dict]:
        """The last `limit` messages that may go in a prompt, oldest first. Hidden ones are skipped, and so is every
        lane-B message, except those of `follow_up_trace` (the lane-B turn this turn follows up on)."""
        rows = self.conn.execute(
            "SELECT * FROM (SELECT * FROM messages WHERE hidden = 0 AND pending = 0 AND (lane = 'A' OR "
            "(? IS NOT NULL AND trace_id = ?)) ORDER BY id DESC LIMIT ?) ORDER BY id",
            (follow_up_trace, follow_up_trace, limit)
        ).fetchall()
        return [dict(r) for r in rows]

    def follow_up_trace(self) -> str | None:
        """The trace of the previous turn if it brought lane-B content in and its reply is visible: this turn is
        then its follow-up (decision 10, the next turn only). Else None."""
        row = self.conn.execute(
            "SELECT trace_id, lane_b_fetched, hidden FROM messages WHERE role = 'assistant' AND pending = 0 "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if row and row["lane_b_fetched"] and not row["hidden"] and row["trace_id"]:
            return row["trace_id"]
        return None

    def add_pending(self, role: str, content: str, channel: str, **meta) -> int:
        """A turn's message or reply before its learning has finished: hidden and pending until settle()."""
        return self.add(role, content, channel, hidden=1, pending=1, **meta)

    def settle(self, ids: list[int]) -> int:
        """Learning finished without hiding these: unhide them. Only rows still pending; a row that was hidden for a
        reason (sensitive, forget, a failed turn, hide_all) is no longer pending and stays hidden."""
        with self.conn:
            return sum(self.conn.execute("UPDATE messages SET hidden = 0, pending = 0 WHERE id = ? AND pending = 1",
                                         (i,)).rowcount for i in ids)

    def hide(self, ids: list[int]) -> None:
        """Hidden for good: also ends pending, so a later settle() can't unhide it."""
        with self.conn:
            self.conn.executemany("UPDATE messages SET hidden = 1, pending = 0 WHERE id = ?", [(i,) for i in ids])

    def with_replies(self, ids: list[int]) -> list[int]:
        """These messages plus NOVA's reply to each (the assistant message from the same turn's trace)."""
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT r.id FROM messages u JOIN messages r ON r.trace_id = u.trace_id AND r.role = 'assistant' "
            f"WHERE u.id IN ({marks}) AND u.trace_id IS NOT NULL", list(ids)).fetchall()
        return sorted(set(ids) | {r["id"] for r in rows})

    def hide_all(self) -> int:
        """Hide every message saved so far, pending ones included (so their learning can't unhide them later).
        Returns how many were newly hidden for good."""
        with self.conn:
            return self.conn.execute(
                "UPDATE messages SET hidden = 1, pending = 0 WHERE hidden = 0 OR pending = 1").rowcount

    def log_tool(self, *, trace_id: str, step: int, tool: str, args: dict, ok: bool, error: str = "",
                 result_chars: int = 0, latency_ms: int = 0, attempts: int = 1) -> int:
        """Record one tool call's redacted summary. There is deliberately no parameter for the result."""
        row = {"created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "trace_id": trace_id,
               "step": step, "tool": tool, "args": json.dumps(args, sort_keys=True), "ok": int(ok), "error": error,
               "result_chars": result_chars, "latency_ms": latency_ms, "attempts": attempts}
        sql = f"INSERT INTO tool_log ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})"
        with self.conn:
            return self.conn.execute(sql, list(row.values())).lastrowid

    def tool_log(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM (SELECT * FROM tool_log ORDER BY id DESC LIMIT ?) ORDER BY id", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self.conn.close()
