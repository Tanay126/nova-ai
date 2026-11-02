# Synthetic data only. Short memory labels: at most 4 words, a first-words fallback, the column added to older
# databases at startup, and a sensitive memory's label treated like its text (encrypted, never sent, never shown).
import json
import logging
import sqlite3

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import config
from app.llm import OpenAICompatLLM
from app.main import app, get_llm, get_memory, get_store
from app.store import Store
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import LABEL_MAX_WORDS, MemoryStore, clean_label

SECRET_LABEL = "Quillfeather rehab"  # appears only in the sensitive memory's label, never in its text


def _store():
    return MemoryStore(":memory:", key=Fernet.generate_key().decode())


@pytest.mark.parametrize("raw, want", [
    ("vegetarian", "vegetarian"),
    ("sister Ava", "sister Ava"),
    ("gym Monday Wednesday Friday mornings at seven", "gym Monday Wednesday Friday"),
    ("lifts at the campus…", "lifts at the campus"),
    ("lifts at the...", "lifts at the"),
    ("  campus gym, ", "campus gym"),
    ("", None), ("  ...  ", None), (None, None),
])
def test_clean_label_is_at_most_four_words_with_no_trailing_ellipsis(raw, want):
    got = clean_label(raw)
    assert got == want
    if got:
        assert len(got.split()) <= LABEL_MAX_WORDS and not got.endswith(("…", "."))


def test_store_label_is_trimmed_and_extracted_memories_use_the_fallback():
    # A label given to the store is trimmed to 4 words. The extractor doesn't write labels (asking for one made it
    # flag diet restrictions as sensitive, 2026-11-02), so extracted memories are named by the 4-word fallback.
    mem = _store()
    m = mem.add("profile", "Lifts at the campus gym.", source="stated", actor="test", label="campus gym Mondays at 7am…")
    assert m.label == "campus gym Mondays at"
    keeper = MemoryKeeper(mem, llm=None)
    res = keeper.apply([{"op": "add", "type": "person", "content": "His sister is Ava Parikh-Rao.", "source": "stated",
                         "label": "a label the extractor shouldn't be able to set"}],
                       {}, "My sister is Ava Parikh-Rao.", None)
    assert len(res.applied) == 1
    ava = next(x for x in mem.active() if "Ava" in x.content)
    assert ava.label is None and ava.short_label == "His sister is Ava"
    assert len(ava.short_label.split()) <= LABEL_MAX_WORDS


def test_update_takes_the_new_label_and_confirm_keeps_it():
    mem = _store()
    m = mem.add("observation", "Seems to like hiking.", source="inferred", actor="test", label="likes hiking")
    assert mem.confirm(m.id).label == "likes hiking"  # same content: label carries over
    new = mem.update(mem.active()[0].id, "Hikes Camelback most Saturdays.", source="stated", actor="test")
    assert new.label is None and new.short_label == "Hikes Camelback most Saturdays"  # new text, no stale label
    newer = mem.update(new.id, "Hikes Camelback on Sundays now.", source="stated", actor="test",
                       label="Camelback Sundays")
    assert newer.short_label == "Camelback Sundays"


@pytest.mark.parametrize("content, want", [
    ("Lifts at the campus gym Monday, Wednesday and Friday at 7am.", "Lifts at the campus"),
    ("Usually busy Monday, Wednesday and Friday mornings.", "Usually busy Monday, Wednesday"),
    ("Is vegetarian.", "Is vegetarian"),
    ("Day 1 of challenge week: went to the gym.", "Day 1 of challenge"),
])
def test_fallback_label_is_the_first_four_words_at_a_word_boundary(content, want):
    m = _store().add("profile", content, source="stated", actor="test")
    assert m.label is None and m.short_label == want
    assert content.startswith(m.short_label) and len(m.short_label.split()) <= LABEL_MAX_WORDS


OLD_MEMORIES = """
CREATE TABLE memories (
    id TEXT PRIMARY KEY, type TEXT NOT NULL, content TEXT NOT NULL, entities TEXT NOT NULL DEFAULT '[]',
    entity_keys TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL, confidence REAL NOT NULL DEFAULT 1.0,
    sensitive INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active', supersedes TEXT,
    derived_from TEXT NOT NULL DEFAULT '[]', source_message_id INTEGER, restriction INTEGER NOT NULL DEFAULT 0,
    due_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
INSERT INTO memories (id, type, content, source, created_at, updated_at)
    VALUES ('old1', 'profile', 'Studies industrial design at ASU.', 'stated', '2026-10-28T00:00:00+00:00',
            '2026-10-28T00:00:00+00:00');
"""


def test_older_database_gets_the_label_column_at_startup(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(OLD_MEMORIES)
        assert "label" not in {r[1] for r in conn.execute("PRAGMA table_info(memories)")}
    mem = MemoryStore(path, key=Fernet.generate_key().decode())
    assert "label" in {r["name"] for r in mem.conn.execute("PRAGMA table_info(memories)")}
    old = mem.get("old1")
    assert old.label is None and old.short_label == "Studies industrial design at"
    new = mem.add("person", "His sister is Ava.", source="stated", actor="test", label="sister Ava")
    mem.close()
    again = MemoryStore(path, key="")  # opening twice doesn't add it twice
    assert again.get(new.id).label == "sister Ava" and again.get("old1").content.startswith("Studies")


def test_sensitive_label_is_encrypted_at_rest_and_wiped_by_purge():
    mem = _store()
    s = mem.add("episode", "His made-up cousin Zed is in rehab.", source="stated", actor="test", sensitive=True,
                label=SECRET_LABEL)
    assert mem.get(s.id).label == SECRET_LABEL  # readable with the key
    raw = mem.conn.execute("SELECT label FROM memories WHERE id = ?", (s.id,)).fetchone()[0]
    assert raw and "Quillfeather" not in raw
    # made sensitive later: the earlier, plaintext version's label is encrypted too
    p = mem.add("profile", "Cousin Zed lives in a made-up town.", source="stated", actor="test", label="Zed Quillfeather")
    flipped = mem.set_sensitive(p.id, True)
    assert flipped.label == "Zed Quillfeather"
    dump = "\n".join(str(tuple(r)) for r in mem.conn.execute("SELECT * FROM memories"))
    assert "Quillfeather" not in dump
    mem.delete(s.id, actor="test")
    mem.conn.execute("UPDATE memories SET updated_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (s.id,))
    assert mem.purge() == 1
    assert mem.conn.execute("SELECT label FROM memories WHERE id = ?", (s.id,)).fetchone()[0] is None


class Gateway:
    """Stands in for /chat/completions for both the chat and the extractor; keeps every request body."""

    def __init__(self, extractor_ops):
        self.extractor_ops, self.bodies = list(extractor_ops), []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.dumps(json.loads(request.content), ensure_ascii=False)
        self.bodies.append(body)
        if "You keep the long-term memory" in body:
            text = json.dumps({"ops": self.extractor_ops.pop(0) if self.extractor_ops else []})
        else:
            text = "Sure."
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    def llm(self):
        return OpenAICompatLLM("https://gateway.test/v1", "k", "fake", transport=httpx.MockTransport(self.handler))


def test_sensitive_label_never_reaches_the_gateway_the_page_or_the_logs(monkeypatch, caplog):
    monkeypatch.setenv("NOVA_LOCAL_UI", "1")
    monkeypatch.setattr(config, "in_container", lambda: False)
    config.get_settings.cache_clear()
    caplog.set_level(logging.DEBUG)
    mem, chat_store = _store(), Store(":memory:")
    parent = mem.add("person", "Has a made-up cousin named Zed.", source="stated", actor="test", entities=["Zed"],
                     label="cousin Zed")
    mem.add("episode", "Zed is in rehab.", source="stated", actor="test", sensitive=True, label=SECRET_LABEL,
            derived_from=[parent.id])
    # turn 1 learns nothing; turn 2 forgets the cousin (m1: sensitive memories are never shown to the extractor)
    gateway = Gateway([[], [{"op": "forget", "target": "m1"}]])
    keeper = MemoryKeeper(mem, gateway.llm(), Recaller(mem, None))
    app.dependency_overrides[get_llm] = gateway.llm
    app.dependency_overrides[get_store] = lambda: chat_store
    app.dependency_overrides[get_memory] = lambda: keeper
    try:
        with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000),
                        headers={"X-NOVA-UI": "1"}) as c:
            page = json.dumps(c.post("/memory/api/list", json={}).json())
            c.post("/chat", json={"text": "what should I cook tonight?"})
            r = c.post("/chat", json={"text": "forget my cousin Zed"}).json()
            c.post("/chat", json={"text": "anything fun this weekend?"})
            changes = json.dumps(c.post("/memory/api/changes", json={}).json())
            history = json.dumps(c.get("/history").json())
    finally:
        app.dependency_overrides.clear()
    assert sum("You keep the long-term memory" in b for b in gateway.bodies) >= 2  # the extractor did run
    assert "made-up cousin" in page and "a private memory" in changes  # the routes really answered
    assert r["reply"].startswith("Done, forgot 2 memories: cousin Zed; plus 1 private one.")
    for where, text in [("gateway", "\n".join(gateway.bodies)), ("memory list", page), ("changes", changes),
                        ("reply/history", history), ("logs", caplog.text)]:
        assert "Quillfeather" not in text, where
        assert "rehab" not in text, where
