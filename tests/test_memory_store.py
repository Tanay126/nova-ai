# Synthetic data only: no real personal details in tests or evals (DECISIONS.md, 2026-10-28).
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet

from memory.store import INFERRED_MAX_CONFIDENCE, MemoryStore, MemoryStoreError

KEY = Fernet.generate_key().decode()


@pytest.fixture
def mem():
    m = MemoryStore(":memory:", key=KEY)
    yield m
    m.close()


def test_add_is_logged_with_source_turn(mem):
    m = mem.add("profile", "Lives in Riverton.", source="stated", actor="extractor", entities=["Riverton"], message_id=7)
    assert (m.status, m.source, m.confidence, m.source_message_id) == ("active", "stated", 1.0, 7)
    (entry,) = mem.log()
    assert (entry["op"], entry["memory_id"], entry["actor"], entry["message_id"]) == ("add", m.id, "extractor", 7)


def test_inferred_memories_are_capped_below_fact(mem):
    m = mem.add("observation", "Seems to work best late at night.", source="inferred", actor="extractor",
                confidence=0.95)
    assert m.confidence == INFERRED_MAX_CONFIDENCE


def test_update_supersedes_instead_of_storing_two_truths(mem):
    old = mem.add("profile", "Lives in Riverton.", source="stated", actor="extractor", entities=["Riverton"])
    new = mem.update(old.id, "Lives in Lakeview.", source="stated", actor="extractor", entities=["Lakeview"])
    assert [m.content for m in mem.active()] == ["Lives in Lakeview."]
    assert mem.get(old.id).status == "superseded" and new.supersedes == old.id
    assert mem.log()[0]["op"] == "update" and mem.log()[0]["prev_id"] == old.id


def test_undo_add_update_and_delete(mem):
    a = mem.add("preference", "Prefers short replies in the morning.", source="stated", actor="extractor")
    b = mem.update(a.id, "Prefers short replies all day.", source="stated", actor="extractor")
    mem.undo(mem.log()[0]["id"])  # undo the update
    assert [m.id for m in mem.active()] == [a.id] and mem.get(b.id).status == "deleted"

    mem.delete(a.id, actor="forget")
    assert mem.active() == []
    mem.undo(mem.log()[0]["id"])  # undo the delete
    assert [m.id for m in mem.active()] == [a.id]

    add_entry = [e for e in mem.log() if e["op"] == "add"][0]
    mem.undo(add_entry["id"])  # undo the original add
    assert mem.active() == []
    assert [e["op"] for e in mem.log()][:2] == ["undo", "undo"]


def test_undo_refuses_when_a_later_change_depends_on_it(mem):
    a = mem.add("profile", "Lives in Riverton.", source="stated", actor="extractor")
    add_entry = mem.log()[0]["id"]
    mem.update(a.id, "Lives in Lakeview.", source="stated", actor="extractor")
    with pytest.raises(MemoryStoreError, match="changed after"):
        mem.undo(add_entry)


def test_undo_twice_is_refused(mem):
    mem.add("profile", "Lives in Riverton.", source="stated", actor="extractor")
    entry = mem.log()[0]["id"]
    mem.undo(entry)
    with pytest.raises(MemoryStoreError, match="already undone"):
        mem.undo(entry)


def test_sensitive_memory_is_encrypted_at_rest(mem):
    m = mem.add("person", "Jordan is recovering from knee surgery.", source="stated", actor="user",
                entities=["Jordan"], sensitive=True)
    raw = mem.conn.execute("SELECT content, entities, entity_keys FROM memories WHERE id = ?", (m.id,)).fetchone()
    assert "Jordan" not in raw["content"] and "knee" not in raw["content"]
    assert "Jordan" not in raw["entities"] and "Jordan" not in raw["entity_keys"]
    assert mem.get(m.id).content == "Jordan is recovering from knee surgery."


def test_sensitive_held_back_unless_asked_for(mem):
    mem.add("person", "Jordan is his cousin.", source="stated", actor="extractor", entities=["Jordan"])
    s = mem.add("person", "Jordan is recovering from knee surgery.", source="stated", actor="user",
                entities=["Jordan"], sensitive=True)
    assert [m.content for m in mem.active()] == ["Jordan is his cousin."]
    assert [m.content for m in mem.by_entity("jordan")] == ["Jordan is his cousin."]
    assert {m.id for m in mem.by_entity("Jordan", include_sensitive=True)} >= {s.id}
    assert mem.get(s.id).held_back


def test_sensitive_without_key_is_refused_not_stored_in_plaintext():
    m = MemoryStore(":memory:")
    with pytest.raises(MemoryStoreError, match="plaintext"):
        m.add("person", "Jordan owes him $200.", source="stated", actor="user", sensitive=True)
    assert m.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 0


def test_wrong_key_gives_readable_error(tmp_path):
    db = tmp_path / "m.db"
    m = MemoryStore(db, key=KEY)
    mid = m.add("person", "Jordan's blood type is O+.", source="stated", actor="user", sensitive=True).id
    m.close()
    with pytest.raises(MemoryStoreError, match="doesn't match"):
        MemoryStore(db, key=Fernet.generate_key().decode()).get(mid)


def test_purge_wipes_old_deleted_content_and_blocks_undo(mem):
    m = mem.add("episode", "Had a rough interview at Acme Corp.", source="stated", actor="extractor")
    mem.delete(m.id, actor="forget")
    delete_entry = mem.log()[0]["id"]
    assert mem.purge() == 0  # still inside the undo window
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
    mem.conn.execute("UPDATE memories SET updated_at = ? WHERE id = ?", (old, m.id))
    assert mem.purge() == 1
    assert mem.get(m.id).content == "" and mem.log()[0]["op"] == "purge"
    with pytest.raises(MemoryStoreError, match="purged"):
        mem.undo(delete_entry)


def test_bad_type_source_and_empty_content_rejected(mem):
    with pytest.raises(MemoryStoreError, match="type"):
        mem.add("rumour", "x", source="stated", actor="extractor")
    with pytest.raises(MemoryStoreError, match="source"):
        mem.add("profile", "x", source="guessed", actor="extractor")
    with pytest.raises(MemoryStoreError, match="content"):
        mem.add("profile", "  ", source="stated", actor="extractor")


def test_schema_rejects_bad_rows_even_without_the_api(mem):
    with pytest.raises(sqlite3.IntegrityError):
        mem.conn.execute("INSERT INTO memories (id, type, content, source, created_at, updated_at) "
                         "VALUES ('x', 'rumour', 'c', 'stated', 'now', 'now')")


def test_shares_a_file_with_conversations(tmp_path):
    from app.store import Store
    db = tmp_path / "nova.db"
    Store(db).add("user", "hi", "web")
    MemoryStore(db).add("profile", "Lives in Riverton.", source="stated", actor="extractor")
    assert Store(db).recent()[0]["content"] == "hi"


def test_forget_removes_fact_and_what_was_derived_only_from_it(mem):
    gym = mem.add("profile", "Lifts at the campus gym Monday, Wednesday and Friday at 7am.", source="stated",
                  actor="extractor")
    trip = mem.add("commitment", "Hiking the Ridge Trail with Sam in March.", source="stated", actor="extractor")
    busy = mem.add("observation", "Usually busy Monday, Wednesday and Friday mornings.", source="inferred",
                   actor="extractor", derived_from=[gym.id])
    early = mem.add("observation", "Tends to be up early.", source="inferred", actor="extractor",
                    derived_from=[busy.id])  # derived from a derived memory
    fit = mem.add("observation", "Wants to be fit for the hike.", source="inferred", actor="extractor",
                  derived_from=[gym.id, trip.id])  # has another source, so it survives
    gone = mem.forget(gym.id)
    assert set(gone) == {gym.id, busy.id, early.id}
    assert {m.id for m in mem.active()} == {trip.id, fit.id}
    assert all(e["actor"] == "forget" for e in mem.log()[:3])


def test_update_keeps_derived_links_on_the_new_version(mem):
    gym = mem.add("profile", "Lifts at the campus gym three mornings a week.", source="stated", actor="extractor")
    busy = mem.add("observation", "Busy most mornings.", source="inferred", actor="extractor", derived_from=[gym.id])
    gym2 = mem.update(gym.id, "Lifts at the campus gym four mornings a week.", source="stated", actor="extractor")
    assert mem.get(busy.id).derived_from == [gym2.id]
    assert set(mem.forget(gym2.id)) == {gym2.id, busy.id}


def test_derived_from_must_exist(mem):
    with pytest.raises(MemoryStoreError, match="No memory"):
        mem.add("observation", "x", source="inferred", actor="extractor", derived_from=["nope"])
