"""What NOVA knows about Tanay: memories plus a log of every change to them.

Rules this enforces (see the nova-builder memory reference and DECISIONS.md):
- Every add, update and delete is written to memory_log with its source, and
  can be undone. Deleted memories stay undoable for PURGE_AFTER_DAYS, then
  purge() wipes their content.
- A contradiction is never two truths: update() supersedes the old memory.
- forget() removes a memory and everything derived only from it.
- Inferred memories carry lower confidence than stated ones.
- Sensitive memories are encrypted at rest (Fernet, key in MEMORY_KEY) and
  are left out of listings unless the caller asks for them. Until routing is
  decided they are held back from chat, so recall must never ask for them.
  Their entities are stored as keyed hashes so they can still be found by name.
"""
import hashlib
import hmac
import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

TYPES = {"profile", "preference", "person", "commitment", "episode", "observation"}
SOURCES = {"stated", "inferred", "tool"}
INFERRED_MAX_CONFIDENCE = 0.6
PURGE_AFTER_DAYS = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id                TEXT PRIMARY KEY,
    type              TEXT NOT NULL CHECK (type IN ('profile', 'preference', 'person', 'commitment',
                                                    'episode', 'observation')),
    content           TEXT NOT NULL,           -- one sentence; a Fernet token when sensitive
    entities          TEXT NOT NULL DEFAULT '[]',  -- JSON list; a Fernet token when sensitive
    entity_keys       TEXT NOT NULL DEFAULT '[]',  -- sensitive only: keyed hashes of entities, for lookup
    source            TEXT NOT NULL CHECK (source IN ('stated', 'inferred', 'tool')),
    confidence        REAL NOT NULL DEFAULT 1.0,
    sensitive         INTEGER NOT NULL DEFAULT 0,
    status            TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'deleted')),
    supersedes        TEXT REFERENCES memories(id),
    derived_from      TEXT NOT NULL DEFAULT '[]',  -- JSON list of memory ids this was concluded from
    source_message_id INTEGER,                 -- the conversation turn it came from
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memories_status ON memories(status);

CREATE TABLE IF NOT EXISTS memory_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    op         TEXT NOT NULL CHECK (op IN ('add', 'update', 'delete', 'undo', 'purge')),
    memory_id  TEXT NOT NULL,
    prev_id    TEXT,                           -- update: the memory it superseded
    undoes     INTEGER REFERENCES memory_log(id),
    actor      TEXT NOT NULL,                  -- 'extractor' | 'user' | 'forget' | 'system'
    message_id INTEGER,
    undone     INTEGER NOT NULL DEFAULT 0
);
"""


class MemoryStoreError(RuntimeError):
    """A memory operation was refused. The message is safe to show in logs and the UI."""


@dataclass
class Memory:
    id: str
    type: str
    content: str
    source: str
    confidence: float
    sensitive: bool
    status: str
    entities: list[str] = field(default_factory=list)
    supersedes: str | None = None
    derived_from: list[str] = field(default_factory=list)
    source_message_id: int | None = None
    created_at: str = ""
    updated_at: str = ""

    @property
    def held_back(self) -> bool:
        """Kept out of chat until sensitive-data routing is decided (DECISIONS.md, 2026-10-28)."""
        return self.sensitive


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MemoryStore:
    def __init__(self, path: str | Path, key: str = ""):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._fernet = Fernet(key.encode()) if key else None
        self._hash_key = hashlib.sha256(b"nova-entity:" + key.encode()).digest()  # used only with a key

    # --- writes -----------------------------------------------------------

    def add(self, type: str, content: str, *, source: str, actor: str, entities: list[str] | None = None,
            confidence: float | None = None, sensitive: bool = False, message_id: int | None = None,
            derived_from: list[str] | None = None) -> Memory:
        for parent in derived_from or []:
            self.get(parent)  # must exist
        mem_id = self._insert(type, content, source, entities or [], confidence, sensitive, None, message_id,
                              derived_from=derived_from or [])
        self._log("add", mem_id, actor, message_id)
        return self.get(mem_id)

    def update(self, old_id: str, content: str, *, source: str, actor: str, entities: list[str] | None = None,
               confidence: float | None = None, message_id: int | None = None) -> Memory:
        """Replace an active memory with a new one that supersedes it. The old one keeps its history."""
        old = self._require(old_id, "active")
        with self.conn:
            new_id = self._insert(old.type, content, source, old.entities if entities is None else entities,
                                  confidence, old.sensitive, old_id, message_id, derived_from=old.derived_from,
                                  commit=False)
            # memories derived from the old version now hang off the new one
            for child in self._children(old_id):
                ids = [new_id if d == old_id else d for d in child.derived_from]
                self.conn.execute("UPDATE memories SET derived_from = ? WHERE id = ?", (json.dumps(ids), child.id))
            self._set_status(old_id, "superseded")
            self._log("update", new_id, actor, message_id, prev_id=old_id, commit=False)
        return self.get(new_id)

    def delete(self, mem_id: str, *, actor: str, message_id: int | None = None) -> None:
        self._require(mem_id, "active")
        with self.conn:
            self._set_status(mem_id, "deleted")
            self._log("delete", mem_id, actor, message_id, commit=False)

    def forget(self, mem_id: str, *, actor: str = "forget", message_id: int | None = None) -> list[str]:
        """Delete a memory and every active memory derived only from deleted ones. Returns the ids deleted.

        A memory with another, still-active source survives: it wasn't derived only from this one.
        """
        self._require(mem_id, "active")
        gone = [mem_id]
        changed = True
        while changed:
            changed = False
            for m in self.active(include_sensitive=True):
                if m.id not in gone and m.derived_from and all(d in gone for d in m.derived_from):
                    gone.append(m.id)
                    changed = True
        for gid in gone:
            self.delete(gid, actor=actor, message_id=message_id)
        return gone

    def undo(self, log_id: int, *, actor: str = "user") -> None:
        """Reverse one add, update or delete. Refuses if a later change depends on it."""
        row = self.conn.execute("SELECT * FROM memory_log WHERE id = ?", (log_id,)).fetchone()
        if not row or row["op"] not in ("add", "update", "delete"):
            raise MemoryStoreError(f"Log entry {log_id} isn't an add, update or delete.")
        if row["undone"]:
            raise MemoryStoreError(f"Log entry {log_id} is already undone.")
        mem = self.get(row["memory_id"])
        if mem.content == "" and mem.status == "deleted":
            raise MemoryStoreError(f"Memory {mem.id} was purged; its content is gone.")
        expected = {"add": "active", "update": "active", "delete": "deleted"}[row["op"]]
        if mem.status != expected:
            raise MemoryStoreError(f"Memory {mem.id} changed after log entry {log_id}; undo that change first.")
        with self.conn:
            if row["op"] == "add":
                self._set_status(mem.id, "deleted")
            elif row["op"] == "update":
                self._set_status(mem.id, "deleted")
                self._set_status(row["prev_id"], "active")
            else:
                self._set_status(mem.id, "active")
            self.conn.execute("UPDATE memory_log SET undone = 1 WHERE id = ?", (log_id,))
            self._log("undo", mem.id, actor, None, undoes=log_id, commit=False)

    def purge(self, older_than_days: int = PURGE_AFTER_DAYS) -> int:
        """Wipe the content of memories deleted more than `older_than_days` ago. Returns how many."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT id FROM memories WHERE status = 'deleted' AND content != '' AND updated_at <= ?",
            (cutoff,)).fetchall()
        with self.conn:
            for r in rows:
                self.conn.execute("UPDATE memories SET content = '', entities = '[]', entity_keys = '[]' "
                                  "WHERE id = ?", (r["id"],))
                self._log("purge", r["id"], "system", None, commit=False)
        return len(rows)

    # --- reads ------------------------------------------------------------

    def get(self, mem_id: str) -> Memory:
        row = self.conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
        if not row:
            raise MemoryStoreError(f"No memory with id {mem_id}.")
        return self._to_memory(row)

    def active(self, *, include_sensitive: bool = False) -> list[Memory]:
        """Active memories, newest first. Sensitive ones only when explicitly asked for."""
        sql = "SELECT * FROM memories WHERE status = 'active'"
        if not include_sensitive:
            sql += " AND sensitive = 0"
        return [self._to_memory(r) for r in self.conn.execute(sql + " ORDER BY created_at DESC, rowid DESC")]

    def by_entity(self, name: str, *, include_sensitive: bool = False) -> list[Memory]:
        wanted = name.strip().lower()
        out = []
        for m in self.active(include_sensitive=include_sensitive):
            if m.sensitive:  # matched by keyed hash, so the name isn't stored in plaintext
                hit = self._entity_key(name) in json.loads(self._row(m.id)["entity_keys"])
            else:
                hit = wanted in (e.lower() for e in m.entities)
            if hit:
                out.append(m)
        return out

    def log(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM memory_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self.conn.close()

    # --- internals --------------------------------------------------------

    def _insert(self, type, content, source, entities, confidence, sensitive, supersedes, message_id,
                derived_from=(), commit=True) -> str:
        if type not in TYPES:
            raise MemoryStoreError(f"Unknown memory type '{type}'. Use one of {sorted(TYPES)}.")
        if source not in SOURCES:
            raise MemoryStoreError(f"Unknown source '{source}'. Use one of {sorted(SOURCES)}.")
        content = content.strip()
        if not content:
            raise MemoryStoreError("A memory needs content.")
        if confidence is None:
            confidence = INFERRED_MAX_CONFIDENCE if source == "inferred" else 1.0
        if source == "inferred":
            confidence = min(confidence, INFERRED_MAX_CONFIDENCE)  # never a fact until he confirms it
        ents = [e.strip() for e in entities if e.strip()]
        stored_content, stored_ents, keys = content, json.dumps(ents), []
        if sensitive:
            if not self._fernet:
                raise MemoryStoreError("MEMORY_KEY isn't set, so a sensitive memory can't be encrypted. "
                                       "Refusing to store it in plaintext.")
            stored_content = self._fernet.encrypt(content.encode()).decode()
            stored_ents = self._fernet.encrypt(stored_ents.encode()).decode()
            keys = [self._entity_key(e) for e in ents]
        mem_id = uuid.uuid4().hex
        now = _now()
        self.conn.execute(
            "INSERT INTO memories (id, type, content, entities, entity_keys, source, confidence, sensitive, "
            "supersedes, derived_from, source_message_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mem_id, type, stored_content, stored_ents, json.dumps(keys), source, confidence, int(sensitive),
             supersedes, json.dumps(list(derived_from)), message_id, now, now))
        if commit:
            self.conn.commit()
        return mem_id

    def _log(self, op, mem_id, actor, message_id, prev_id=None, undoes=None, commit=True) -> None:
        self.conn.execute(
            "INSERT INTO memory_log (at, op, memory_id, prev_id, undoes, actor, message_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", (_now(), op, mem_id, prev_id, undoes, actor, message_id))
        if commit:
            self.conn.commit()

    def _set_status(self, mem_id: str, status: str) -> None:
        self.conn.execute("UPDATE memories SET status = ?, updated_at = ? WHERE id = ?", (status, _now(), mem_id))

    def _require(self, mem_id: str, status: str) -> Memory:
        mem = self.get(mem_id)
        if mem.status != status:
            raise MemoryStoreError(f"Memory {mem_id} is {mem.status}, not {status}.")
        return mem

    def _children(self, mem_id: str) -> list[Memory]:
        return [m for m in self.active(include_sensitive=True) if mem_id in m.derived_from]

    def _row(self, mem_id: str) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()

    def _entity_key(self, name: str) -> str:
        return hmac.new(self._hash_key, name.strip().lower().encode(), hashlib.sha256).hexdigest()[:32]

    def _to_memory(self, row: sqlite3.Row) -> Memory:
        content, ents = row["content"], row["entities"]
        if row["sensitive"] and content:
            if not self._fernet:
                content, ents = "(encrypted; MEMORY_KEY not set)", "[]"
            else:
                try:
                    content = self._fernet.decrypt(content.encode()).decode()
                    ents = self._fernet.decrypt(ents.encode()).decode()
                except InvalidToken as e:
                    raise MemoryStoreError("MEMORY_KEY doesn't match the key these memories were "
                                           "encrypted with.") from e
        return Memory(id=row["id"], type=row["type"], content=content, source=row["source"],
                      confidence=row["confidence"], sensitive=bool(row["sensitive"]), status=row["status"],
                      entities=json.loads(ents), supersedes=row["supersedes"],
                      derived_from=json.loads(row["derived_from"]),
                      source_message_id=row["source_message_id"], created_at=row["created_at"],
                      updated_at=row["updated_at"])
