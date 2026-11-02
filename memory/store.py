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
- Making a memory sensitive encrypts every stored version of its text (earlier versions in the change
  history included) and deletes their vectors. Making one non-sensitive needs an explicit confirmation,
  because its text will then go to the gateway for embedding and in chat. Undo never flips the flag.
- Each memory can carry a short label (at most LABEL_MAX_WORDS words) used to name it back to him; without one,
  its first words stand in. A sensitive memory's label is encrypted like its text and wiped by purge().
- Sensitive memories are never embedded. Each vector is stored with the ID of the model that made it,
  and searches only compare vectors from the same model (sqlite-vec, brute force: fine at this size).
"""
import hashlib
import hmac
import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import sqlite_vec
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
    restriction       INTEGER NOT NULL DEFAULT 0,  -- diet, allergy, can't/won't: kept in his words
    due_at            TEXT,                    -- commitments only: local 'YYYY-MM-DD' or 'YYYY-MM-DDTHH:MM'
    label             TEXT,                    -- at most LABEL_MAX_WORDS words naming it; a Fernet token when sensitive
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS memories_status ON memories(status);

CREATE TABLE IF NOT EXISTS memory_embeddings (
    memory_id  TEXT PRIMARY KEY REFERENCES memories(id),
    model      TEXT NOT NULL,                  -- embedding model ID; only same-model vectors are compared
    vector     BLOB NOT NULL,                  -- float32, sqlite-vec format
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    op         TEXT NOT NULL CHECK (op IN ('add', 'update', 'delete', 'undo', 'purge')),
    memory_id  TEXT NOT NULL,
    prev_id    TEXT,                           -- update: the memory it superseded
    undoes     INTEGER REFERENCES memory_log(id),
    actor      TEXT NOT NULL,                  -- 'extractor' | 'user' | 'forget' | 'system'
    message_id INTEGER,
    undone     INTEGER NOT NULL DEFAULT 0,
    flag       TEXT                            -- update only: 'sensitive' | 'not_sensitive' when it flipped the flag
);
"""
# Columns added after the first release; created on older databases at startup.
LATER_COLUMNS = {"memories": {"restriction": "INTEGER NOT NULL DEFAULT 0", "due_at": "TEXT", "label": "TEXT"},
                 "memory_log": {"flag": "TEXT"}}
LABEL_MAX_WORDS = 4  # a short name for a memory, used where it's named back to him (the forget reply)
GATEWAY_WARNING = ("Making this memory non-sensitive means its text will be sent to the gateway for embedding "
                   "and in chat. Confirm to go ahead.")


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
    restriction: bool = False
    due_at: str | None = None
    created_at: str = ""
    updated_at: str = ""
    label: str | None = None  # as stored (the extractor's); None for memories from before labels or without one

    @property
    def held_back(self) -> bool:
        """Kept out of chat until sensitive-data routing is decided (DECISIONS.md, 2026-10-28)."""
        return self.sensitive

    @property
    def short_label(self) -> str:
        """The stored label, or else the first LABEL_MAX_WORDS words of the content. Sensitive like the text."""
        return self.label or clean_label(self.content) or ""


def clean_label(text: str | None) -> str | None:
    """At most LABEL_MAX_WORDS whole words, with no trailing ellipsis or punctuation. None if nothing is left."""
    words = str(text or "").replace("…", " ").split()[:LABEL_MAX_WORDS]
    label = " ".join(words).rstrip(" .,;:!?-–—\"'")
    while label.endswith(".."):
        label = label.rstrip(".")
    return label or None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check_due(type: str, due_at: str | None) -> str | None:
    if due_at is None:
        return None
    if type != "commitment":
        raise MemoryStoreError("Only commitments have a due date.")
    try:
        datetime.fromisoformat(due_at)
    except ValueError:
        raise MemoryStoreError(f"Due date {due_at!r} isn't YYYY-MM-DD or YYYY-MM-DDTHH:MM.") from None
    return due_at[:16]


class MemoryStore:
    def __init__(self, path: str | Path, key: str = ""):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        try:
            self.conn.enable_load_extension(True)
            sqlite_vec.load(self.conn)
            self.conn.enable_load_extension(False)
        except AttributeError as e:
            raise MemoryStoreError("This Python's sqlite3 can't load extensions, so sqlite-vec won't load. "
                                   "Use uv's managed Python (pyproject.toml sets this).") from e
        self.conn.executescript(SCHEMA)
        for table, cols in LATER_COLUMNS.items():
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for col, ddl in cols.items():
                if col not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        self._fernet = Fernet(key.encode()) if key else None
        self._hash_key = hashlib.sha256(b"nova-entity:" + key.encode()).digest()  # used only with a key

    # --- writes -----------------------------------------------------------

    def add(self, type: str, content: str, *, source: str, actor: str, entities: list[str] | None = None,
            confidence: float | None = None, sensitive: bool = False, message_id: int | None = None,
            derived_from: list[str] | None = None, restriction: bool = False,
            due_at: str | None = None, label: str | None = None) -> Memory:
        for parent in derived_from or []:
            self.get(parent)  # must exist
        mem_id = self._insert(type, content, source, entities or [], confidence, sensitive, None, message_id,
                              derived_from=derived_from or [], restriction=restriction, due_at=due_at, label=label)
        self._log("add", mem_id, actor, message_id)
        return self.get(mem_id)

    def update(self, old_id: str, content: str, *, source: str, actor: str, entities: list[str] | None = None,
               confidence: float | None = None, message_id: int | None = None, restriction: bool | None = None,
               due_at: str | None = None, label: str | None = None) -> Memory:
        """Replace an active memory with a new one that supersedes it. The old one keeps its history.

        `restriction` and `due_at` carry over from the old memory unless given. The label carries over only when
        the content is unchanged (a confirm); new content without a label falls back to its first words.
        """
        old = self._require(old_id, "active")
        with self.conn:
            new_id = self._insert(old.type, content, source, old.entities if entities is None else entities,
                                  confidence, old.sensitive, old_id, message_id, derived_from=old.derived_from,
                                  restriction=old.restriction if restriction is None else restriction,
                                  due_at=old.due_at if due_at is None else due_at,
                                  label=label if label is not None else
                                  (old.label if content.strip() == old.content else None), commit=False)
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
        gone = self.forget_preview(mem_id)
        for gid in gone:
            self.delete(gid, actor=actor, message_id=message_id)
        return gone

    def forget_preview(self, mem_id: str) -> list[str]:
        """The ids forget() would delete, the memory itself first. Changes nothing."""
        self._require(mem_id, "active")
        gone = [mem_id]
        changed = True
        while changed:
            changed = False
            for m in self.active(include_sensitive=True):
                if m.id not in gone and m.derived_from and all(d in gone for d in m.derived_from):
                    gone.append(m.id)
                    changed = True
        return gone

    def derived_not_sensitive(self, mem_id: str) -> list[str]:
        """Active non-sensitive memories derived from this one, directly or through others (partly is enough:
        they may restate it). The memory page asks before making these sensitive too; nothing changes here."""
        self._require(mem_id, "active")
        found, frontier = [], {mem_id}
        while frontier:
            kids = [m for m in self.active(include_sensitive=True)
                    if m.id not in found and m.id != mem_id and frontier & set(m.derived_from)]
            frontier = {m.id for m in kids}
            found += [m.id for m in kids]
        return [i for i in found if not self.get(i).sensitive]

    def source_message_ids(self, mem_ids: list[str]) -> list[int]:
        """The conversation turns these memories, and every stored version of them, came from."""
        ids = {self._row(v)["source_message_id"] for m in mem_ids for v in self._versions(m)}
        return sorted(i for i in ids if i is not None)

    def confirm(self, mem_id: str, *, actor: str = "user") -> Memory:
        """He confirmed an inferred memory: it becomes stated, at full confidence. A logged update, so undoable."""
        old = self._require(mem_id, "active")
        if old.source != "inferred":
            raise MemoryStoreError(f"Memory {mem_id} is {old.source}, not inferred; there's nothing to confirm.")
        return self.update(mem_id, old.content, source="stated", actor=actor)

    def set_sensitive(self, mem_id: str, sensitive: bool, *, actor: str = "user",
                      confirm_gateway: bool = False) -> Memory:
        """Flip the sensitive flag through a logged update that supersedes the memory.

        Making it sensitive encrypts the new version, encrypts every earlier version still holding the text in
        plaintext (the change history), and deletes all their vectors. Making it non-sensitive refuses unless
        `confirm_gateway` is True (see GATEWAY_WARNING); earlier versions stay encrypted.
        """
        old = self._require(mem_id, "active")
        if old.sensitive == sensitive:
            raise MemoryStoreError(f"Memory {mem_id} is already {'sensitive' if sensitive else 'not sensitive'}.")
        if not self._fernet:
            raise MemoryStoreError("MEMORY_KEY isn't set, so sensitive memories can't be encrypted or read.")
        if not sensitive and not confirm_gateway:
            raise MemoryStoreError(GATEWAY_WARNING)
        with self.conn:
            new_id = self._insert(old.type, old.content, old.source, old.entities, old.confidence, sensitive,
                                  old.id, None, derived_from=old.derived_from, restriction=old.restriction,
                                  due_at=old.due_at, label=old.label, commit=False)
            for child in self._children(old.id):
                ids = [new_id if d == old.id else d for d in child.derived_from]
                self.conn.execute("UPDATE memories SET derived_from = ? WHERE id = ?", (json.dumps(ids), child.id))
            self._set_status(old.id, "superseded")
            if sensitive:
                for vid in self._versions(old.id):
                    self._encrypt_in_place(vid)
            self._log("update", new_id, actor, None, prev_id=old.id,
                      flag="sensitive" if sensitive else "not_sensitive", commit=False)
        return self.get(new_id)

    def undo(self, log_id: int, *, actor: str = "user") -> None:
        """Reverse one add, update or delete. Refuses if a later change depends on it."""
        if problem := self.undo_problem(log_id):
            raise MemoryStoreError(problem)
        row = self.log_entry(log_id)
        mem = self.get(row["memory_id"])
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

    def undo_problem(self, log_id: int) -> str | None:
        """Why undo(log_id) would be refused, or None if it would work. Changes nothing."""
        row = self.log_entry(log_id)
        if not row or row["op"] not in ("add", "update", "delete"):
            return f"Log entry {log_id} isn't an add, update or delete."
        if row["undone"]:
            return f"Log entry {log_id} is already undone."
        if row["flag"]:
            return ("That change made the memory sensitive or not sensitive. Undo doesn't flip the flag; use the "
                    "sensitive switch on the memory instead.")
        mem = self.get(row["memory_id"])
        if mem.content == "" and mem.status == "deleted":
            return f"Memory {mem.id} was purged; its content is gone."
        expected = {"add": "active", "update": "active", "delete": "deleted"}[row["op"]]
        if mem.status != expected:
            return f"Memory {mem.id} changed after log entry {log_id}; undo that change first."
        return None

    def purge(self, older_than_days: int = PURGE_AFTER_DAYS) -> int:
        """Wipe the content of memories deleted more than `older_than_days` ago. Returns how many."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT id FROM memories WHERE status = 'deleted' AND content != '' AND updated_at <= ?",
            (cutoff,)).fetchall()
        with self.conn:
            for r in rows:
                self.conn.execute("UPDATE memories SET content = '', entities = '[]', entity_keys = '[]', label = NULL "
                                  "WHERE id = ?", (r["id"],))
                self.conn.execute("DELETE FROM memory_embeddings WHERE memory_id = ?", (r["id"],))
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

    def upcoming(self, until: str) -> list[Memory]:
        """Active, non-sensitive commitments due on or before `until` (local ISO), overdue ones included."""
        rows = self.conn.execute(
            "SELECT * FROM memories WHERE status = 'active' AND sensitive = 0 AND type = 'commitment' "
            "AND due_at IS NOT NULL AND due_at <= ? ORDER BY due_at", (until,))
        return [self._to_memory(r) for r in rows]

    # --- vectors (never for sensitive memories) -----------------------------

    def needs_embedding(self, model: str) -> list[Memory]:
        """Active non-sensitive memories with no vector from `model`: new ones, or ones from an older model."""
        rows = self.conn.execute(
            "SELECT m.* FROM memories m LEFT JOIN memory_embeddings e ON e.memory_id = m.id "
            "WHERE m.status = 'active' AND m.sensitive = 0 AND (e.model IS NULL OR e.model != ?) "
            "ORDER BY m.created_at, m.rowid", (model,))
        return [self._to_memory(r) for r in rows]

    def set_embeddings(self, model: str, vectors: list[tuple[str, list[float]]]) -> None:
        with self.conn:
            for mem_id, vec in vectors:
                if self.get(mem_id).sensitive:
                    raise MemoryStoreError(f"Memory {mem_id} is sensitive; sensitive memories are never embedded.")
                self.conn.execute(
                    "INSERT OR REPLACE INTO memory_embeddings (memory_id, model, vector, created_at) "
                    "VALUES (?, ?, ?, ?)", (mem_id, model, sqlite_vec.serialize_float32(vec), _now()))

    def nearest(self, vector: list[float], model: str, k: int) -> list[tuple[Memory, float]]:
        """Up to k active non-sensitive memories most similar to `vector`, as (memory, cosine similarity)."""
        try:
            rows = self.conn.execute(
                "SELECT m.*, vec_distance_cosine(e.vector, ?) AS dist FROM memory_embeddings e "
                "JOIN memories m ON m.id = e.memory_id "
                "WHERE e.model = ? AND m.status = 'active' AND m.sensitive = 0 ORDER BY dist LIMIT ?",
                (sqlite_vec.serialize_float32(vector), model, k)).fetchall()
        except sqlite3.OperationalError as e:  # e.g. a vector of the wrong length
            raise MemoryStoreError(f"Vector search failed: {e}") from e
        return [(self._to_memory(r), 1.0 - r["dist"]) for r in rows]

    def log_entry(self, log_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM memory_log WHERE id = ?", (log_id,)).fetchone()
        return dict(row) if row else None

    def log(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM memory_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self.conn.close()

    # --- internals --------------------------------------------------------

    def _insert(self, type, content, source, entities, confidence, sensitive, supersedes, message_id,
                derived_from=(), restriction=False, due_at=None, label=None, commit=True) -> str:
        if type not in TYPES:
            raise MemoryStoreError(f"Unknown memory type '{type}'. Use one of {sorted(TYPES)}.")
        if source not in SOURCES:
            raise MemoryStoreError(f"Unknown source '{source}'. Use one of {sorted(SOURCES)}.")
        content = content.strip()
        if not content:
            raise MemoryStoreError("A memory needs content.")
        due_at = _check_due(type, due_at)
        if confidence is None:
            confidence = INFERRED_MAX_CONFIDENCE if source == "inferred" else 1.0
        if source == "inferred":
            confidence = min(confidence, INFERRED_MAX_CONFIDENCE)  # never a fact until he confirms it
        ents = [e.strip() for e in entities if e.strip()]
        label = clean_label(label)
        stored_content, stored_ents, stored_label, keys = content, json.dumps(ents), label, []
        if sensitive:
            if not self._fernet:
                raise MemoryStoreError("MEMORY_KEY isn't set, so a sensitive memory can't be encrypted. "
                                       "Refusing to store it in plaintext.")
            stored_content = self._fernet.encrypt(content.encode()).decode()
            stored_ents = self._fernet.encrypt(stored_ents.encode()).decode()
            if label:
                stored_label = self._fernet.encrypt(label.encode()).decode()
            keys = [self._entity_key(e) for e in ents]
        mem_id = uuid.uuid4().hex
        now = _now()
        self.conn.execute(
            "INSERT INTO memories (id, type, content, entities, entity_keys, source, confidence, sensitive, "
            "supersedes, derived_from, source_message_id, restriction, due_at, label, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mem_id, type, stored_content, stored_ents, json.dumps(keys), source, confidence, int(sensitive),
             supersedes, json.dumps(list(derived_from)), message_id, int(bool(restriction)), due_at, stored_label,
             now, now))
        if commit:
            self.conn.commit()
        return mem_id

    def _log(self, op, mem_id, actor, message_id, prev_id=None, undoes=None, flag=None, commit=True) -> None:
        self.conn.execute(
            "INSERT INTO memory_log (at, op, memory_id, prev_id, undoes, actor, message_id, flag) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (_now(), op, mem_id, prev_id, undoes, actor, message_id, flag))
        if commit:
            self.conn.commit()

    def _set_status(self, mem_id: str, status: str) -> None:
        self.conn.execute("UPDATE memories SET status = ?, updated_at = ? WHERE id = ?", (status, _now(), mem_id))

    def _require(self, mem_id: str, status: str) -> Memory:
        mem = self.get(mem_id)
        if mem.status != status:
            raise MemoryStoreError(f"Memory {mem_id} is {mem.status}, not {status}.")
        return mem

    def _versions(self, mem_id: str) -> list[str]:
        """Every stored version of a memory: rows linked to it by `supersedes`, in either direction.

        Either direction, because an undone edit leaves a deleted newer version that still holds its text.
        """
        seen, todo = set(), [mem_id]
        while todo:
            vid = todo.pop()
            if vid in seen:
                continue
            seen.add(vid)
            row = self._row(vid)
            if row["supersedes"]:
                todo.append(row["supersedes"])
            todo += [r["id"] for r in self.conn.execute("SELECT id FROM memories WHERE supersedes = ?", (vid,))]
        return sorted(seen)

    def _encrypt_in_place(self, mem_id: str) -> None:
        """Encrypt a stored version's text and drop its vector. Purged (empty) and already-sensitive rows only
        lose the vector."""
        row = self._row(mem_id)
        if not row["sensitive"] and row["content"]:
            ents = json.loads(row["entities"])
            label = self._fernet.encrypt(row["label"].encode()).decode() if row["label"] else None
            self.conn.execute(
                "UPDATE memories SET content = ?, entities = ?, entity_keys = ?, label = ?, sensitive = 1 WHERE id = ?",
                (self._fernet.encrypt(row["content"].encode()).decode(),
                 self._fernet.encrypt(row["entities"].encode()).decode(),
                 json.dumps([self._entity_key(e) for e in ents]), label, mem_id))
        self.conn.execute("DELETE FROM memory_embeddings WHERE memory_id = ?", (mem_id,))

    def _children(self, mem_id: str) -> list[Memory]:
        return [m for m in self.active(include_sensitive=True) if mem_id in m.derived_from]

    def _row(self, mem_id: str) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()

    def _entity_key(self, name: str) -> str:
        return hmac.new(self._hash_key, name.strip().lower().encode(), hashlib.sha256).hexdigest()[:32]

    def _to_memory(self, row: sqlite3.Row) -> Memory:
        content, ents, label = row["content"], row["entities"], row["label"]
        if row["sensitive"] and content:
            if not self._fernet:
                content, ents, label = "(encrypted; MEMORY_KEY not set)", "[]", None
            else:
                try:
                    content = self._fernet.decrypt(content.encode()).decode()
                    ents = self._fernet.decrypt(ents.encode()).decode()
                    label = self._fernet.decrypt(label.encode()).decode() if label else None
                except InvalidToken as e:
                    raise MemoryStoreError("MEMORY_KEY doesn't match the key these memories were "
                                           "encrypted with.") from e
        return Memory(id=row["id"], type=row["type"], content=content, source=row["source"],
                      confidence=row["confidence"], sensitive=bool(row["sensitive"]), status=row["status"],
                      entities=json.loads(ents), supersedes=row["supersedes"],
                      derived_from=json.loads(row["derived_from"]),
                      source_message_id=row["source_message_id"], restriction=bool(row["restriction"]),
                      due_at=row["due_at"], created_at=row["created_at"],
                      updated_at=row["updated_at"], label=label)
