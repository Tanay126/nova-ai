"""Conversation storage in SQLite.

One thread for every channel (see DECISIONS.md), so a chat started on the
web can continue on Telegram. Each assistant message keeps its trace id,
provider, token counts and latency for debugging and cost tracking later.
"""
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
    latency_ms    INTEGER
);
"""


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def add(self, role: str, content: str, channel: str, **meta) -> int:
        cols = {"role": role, "content": content, "channel": channel,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **meta}
        sql = f"INSERT INTO messages ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        with self.conn:
            return self.conn.execute(sql, list(cols.values())).lastrowid

    def recent(self, limit: int = 20) -> list[dict]:
        """The last `limit` messages, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM (SELECT * FROM messages ORDER BY id DESC LIMIT ?) ORDER BY id", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self.conn.close()
