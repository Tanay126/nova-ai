# Synthetic data only. Messages holding now-sensitive text are hidden from every later prompt, checked on the
# request bodies that would actually leave the machine (a recording transport, as the held_back eval uses).
import json
import sqlite3

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import config
from app.llm import LLMReply, OpenAICompatLLM
from app.main import app, get_llm, get_memory, get_store
from app.store import Store
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import MemoryStore

UI = {"X-NOVA-UI": "1"}


class RecordingGateway:
    """Stands in for /chat/completions: keeps every request body and answers with scripted replies."""

    def __init__(self, replies):
        self.replies, self.bodies = list(replies), []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.dumps(json.loads(request.content), ensure_ascii=False))
        text = self.replies.pop(0) if self.replies else "Okay."
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    def llm(self):
        return OpenAICompatLLM("https://gateway.test/v1", "k", "fake-chat", transport=httpx.MockTransport(self.handler))


class Extractor:
    def __init__(self, *outputs):
        self.outputs = list(outputs)

    async def chat(self, messages, tools=None):
        return LLMReply(text=json.dumps({"ops": self.outputs.pop(0) if self.outputs else []}), provider="fake",
                        model="fake-1")


@pytest.fixture
def make(monkeypatch):
    monkeypatch.setenv("NOVA_LOCAL_UI", "1")
    monkeypatch.setattr(config, "in_container", lambda: False)
    config.get_settings.cache_clear()

    def _make(replies, extractor_ops=()):
        gateway = RecordingGateway(replies)
        mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
        chat_store = Store(":memory:")
        keeper = MemoryKeeper(mem, Extractor(*extractor_ops), Recaller(mem, None))
        app.dependency_overrides[get_llm] = gateway.llm
        app.dependency_overrides[get_store] = lambda: chat_store
        app.dependency_overrides[get_memory] = lambda: keeper
        return gateway, mem, chat_store

    yield _make
    app.dependency_overrides.clear()


def client():
    return TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000), headers=UI)


def test_making_a_memory_sensitive_hides_the_conversation_so_far(make):
    gateway, mem, chat_store = make(["Quokka Labs, nice. When do you start?", "Monday, got it.", "Sure.", "Sure."])
    with client() as c:
        c.post("/chat", json={"text": "My made-up cousin Zed just got a job at Quokka Labs."})
        c.post("/chat", json={"text": "He starts Monday."})
        assert "Quokka Labs" in gateway.bodies[-1]  # before the switch the window carries it
        m = mem.add("person", "Cousin Zed works at Quokka Labs.", source="stated", actor="test", entities=["Zed"])
        r = c.post(f"/memory/api/memories/{m.id}/sensitive", json={"sensitive": True, "expect_derived": []})
        assert r.status_code == 200 and r.json()["messages_hidden"] == 4
        c.post("/chat", json={"text": "what should I cook tonight?"})
        sent = gateway.bodies[-1]
        for text in ["Quokka", "When do you start?", "He starts Monday", "Monday, got it."]:  # his and NOVA's
            assert text not in sent
        assert "what should I cook tonight?" in sent
        c.post("/chat", json={"text": "something with rice"})
        assert "what should I cook tonight?" in gateway.bodies[-1]  # later messages still go (c)
        assert len(c.get("/history").json()) == 8  # nothing is lost locally


def test_a_sensitive_memory_from_the_extractor_hides_its_turn_from_the_next_one(make):
    sensitive_add = {"op": "add", "type": "person", "content": "His made-up cousin Zed is in rehab.",
                     "source": "stated", "entities": ["Zed"], "sensitive": True, "asked_to_remember": True}
    gateway, mem, chat_store = make(["Oolong, good pick.", "I'll keep that to myself.", "Sure."],
                                    extractor_ops=[[], [sensitive_add]])
    with client() as c:
        c.post("/chat", json={"text": "I've been drinking oolong tea lately."})
        c.post("/chat", json={"text": "Please remember my made-up cousin Zed is in rehab."})
        assert "rehab" in gateway.bodies[-1]  # the turn he types it still reaches the gateway (unavoidable)
        c.post("/chat", json={"text": "any plans for the weekend?"})
        sent = gateway.bodies[-1]
        assert "rehab" not in sent and "I'll keep that to myself." not in sent
        assert "oolong tea" in sent and "Oolong, good pick." in sent  # non-sensitive turns still go (c)
    assert [m.sensitive for m in mem.active(include_sensitive=True)] == [True]
    assert [r["hidden"] for r in chat_store.recent()] == [0, 0, 1, 1, 0, 0]


def test_derived_memories_are_listed_and_changed_only_when_he_says_so(make):
    _, mem, _ = make([])
    gym = mem.add("profile", "Goes to a made-up clinic every Tuesday.", source="stated", actor="test")
    busy = mem.add("observation", "Busy Tuesday afternoons.", source="inferred", actor="test", derived_from=[gym.id])
    early = mem.add("observation", "Leaves early on Tuesdays.", source="inferred", actor="test",
                    derived_from=[busy.id])
    mem.add("profile", "Studies industrial design.", source="stated", actor="test")  # unrelated
    with client() as c:
        p = c.post(f"/memory/api/memories/{gym.id}/sensitive-preview", json={}).json()
        assert {d["id"] for d in p["derived"]} == {busy.id, early.id}
        assert not any(mem.get(i).sensitive for i in (busy.id, early.id))  # the preview changed nothing
        stale = c.post(f"/memory/api/memories/{gym.id}/sensitive", json={"sensitive": True, "expect_derived": []})
        assert stale.status_code == 409 and not mem.get(gym.id).sensitive
        ids = [d["id"] for d in p["derived"]]
        r = c.post(f"/memory/api/memories/{gym.id}/sensitive", json={"sensitive": True, "expect_derived": ids})
        assert r.status_code == 200 and r.json()["also_made_sensitive"] == []
        assert {m.content for m in mem.active()} == {"Leaves early on Tuesdays.", "Busy Tuesday afternoons.",
                                                     "Studies industrial design."}  # untouched: he said no
        assert set(mem.derived_not_sensitive(r.json()["id"])) == {busy.id, early.id}  # still linked, still plain

    _, mem2, _ = make([])
    a = mem2.add("profile", "Goes to a made-up clinic every Tuesday.", source="stated", actor="test")
    b = mem2.add("observation", "Busy Tuesday afternoons.", source="inferred", actor="test", derived_from=[a.id])
    with client() as c:
        r = c.post(f"/memory/api/memories/{a.id}/sensitive",
                   json={"sensitive": True, "expect_derived": [b.id], "include_derived": True})
        assert r.status_code == 200 and r.json()["also_made_sensitive"] == [b.id]
    assert mem2.active() == []  # both held back now


def test_older_messages_table_gets_the_hidden_column(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript("""CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL,
        content TEXT NOT NULL, channel TEXT NOT NULL, created_at TEXT NOT NULL, trace_id TEXT, provider TEXT,
        model TEXT, input_tokens INTEGER, output_tokens INTEGER, latency_ms INTEGER);
        INSERT INTO messages (role, content, channel, created_at) VALUES ('user', 'hi', 'web', '2026-10-30');""")
    conn.commit()
    conn.close()
    s = Store(db)
    assert s.recent()[0]["hidden"] == 0 and len(s.for_prompt()) == 1
    s.hide_all()
    assert s.for_prompt() == [] and len(s.recent()) == 1


# --- forgetting hides what it removed (step 5 follow-up) ---

GYM = {"op": "add", "type": "profile", "content": "Lifts at the made-up Ironbark gym at 7am.", "source": "stated",
       "entities": ["Ironbark"]}


def test_forget_hides_source_turns_earlier_versions_the_request_and_the_confirmation(make):
    moved = {"op": "update", "target": "m1", "content": "Lifts at the made-up Ironbark gym at 6am.",
             "source": "stated"}
    gateway, mem, chat_store = make(
        ["Ironbark at 7, solid.", "6am, brave.", "Oolong, good pick.", "Done, your Ironbark sessions are gone.",
         "Maybe a long walk."],
        extractor_ops=[[GYM], [moved], [], [{"op": "forget", "target": "m1"}], []])
    with client() as c:
        c.post("/chat", json={"text": "I lift at the made-up Ironbark gym at 7am."})
        c.post("/chat", json={"text": "Actually I moved my Ironbark sessions to 6am."})
        c.post("/chat", json={"text": "I've been drinking oolong tea lately."})
        confirmation = c.post("/chat", json={"text": "forget my gym stuff"}).json()["reply"]
        assert mem.active() == []
        c.post("/chat", json={"text": "what should I do this weekend?"})
        sent = gateway.bodies[-1]
        for text in ["Ironbark", "6am", "forget my gym stuff", confirmation, "Ironbark at 7, solid.", "brave"]:
            assert text not in sent
        assert "I've been drinking oolong tea lately." in sent and "Oolong, good pick." in sent  # unrelated
        assert "what should I do this weekend?" in sent
        assert len(c.get("/history").json()) == 10  # all kept locally

        hidden = [r["hidden"] for r in chat_store.recent()]
        log_id = next(e["id"] for e in mem.log() if e["op"] == "delete")
        mem.undo(log_id)  # the memory comes back...
        assert [r["hidden"] for r in chat_store.recent()] == hidden  # ...its turns stay hidden


def test_deleting_from_the_page_hides_the_source_turns(make):
    gateway, mem, chat_store = make(["Ironbark at 7, solid.", "Oolong, good pick.", "Sure."],
                                    extractor_ops=[[GYM], []])
    with client() as c:
        c.post("/chat", json={"text": "I lift at the made-up Ironbark gym at 7am."})
        c.post("/chat", json={"text": "I've been drinking oolong tea lately."})
        (gym,) = mem.active()
        r = c.post(f"/memory/api/memories/{gym.id}/forget", json={"expect": [gym.id]})
        assert r.status_code == 200
        c.post("/chat", json={"text": "anything for the weekend?"})
        sent = gateway.bodies[-1]
        assert "Ironbark" not in sent and "oolong tea" in sent  # his turn and NOVA's reply to it


# --- fail closed when learning is slow ---

class SlowExtractor:
    """Takes `delay` seconds per call (or raises), then returns the next ops."""

    def __init__(self, delay, *outputs, error=None):
        self.delay, self.outputs, self.error = delay, list(outputs), error

    async def chat(self, messages, tools=None):
        import asyncio
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return LLMReply(text=json.dumps({"ops": self.outputs.pop(0) if self.outputs else []}), provider="fake",
                        model="fake-1")


def _slow(make, monkeypatch, extractor, replies):
    from app import agent
    monkeypatch.setattr(agent, "LEARN_WAIT_S", 0.2)
    gateway, mem, chat_store = make(replies)
    keeper = MemoryKeeper(mem, extractor, Recaller(mem, None))
    app.dependency_overrides[get_memory] = lambda: keeper
    return gateway, mem, chat_store


def test_unfinished_learning_leaves_its_turn_out_without_hanging(make, monkeypatch):
    import time
    sensitive_add = {"op": "add", "type": "person", "content": "His made-up cousin Zed is in rehab.",
                     "source": "stated", "sensitive": True, "asked_to_remember": True}
    gateway, mem, _ = _slow(make, monkeypatch, SlowExtractor(0.6, [sensitive_add], [], []),
                            ["I'll keep that to myself.", "Sure.", "Sure."])
    with client() as c:
        c.post("/chat", json={"text": "Please remember my made-up cousin Zed is in rehab."})
        start = time.perf_counter()
        r = c.post("/chat", json={"text": "what's for dinner?"})  # turn 1's learning is still running
        assert r.status_code == 200 and time.perf_counter() - start < 0.5  # waited ~0.2 s, not the full 0.6 s
        sent = gateway.bodies[-1]
        assert "rehab" not in sent and "I'll keep that to myself." not in sent and "what's for dinner?" in sent
        time.sleep(1.5)  # both turns' learning (one at a time, 0.6 s each) finishes; turn 1 is hidden for good
        c.post("/chat", json={"text": "and dessert?"})
        sent = gateway.bodies[-1]
        assert "rehab" not in sent and "what's for dinner?" in sent  # turn 2 is back once its learning is done


def test_slow_learning_that_stores_nothing_sensitive_brings_its_turn_back(make, monkeypatch):
    import time
    gateway, _, _ = _slow(make, monkeypatch, SlowExtractor(0.6, [], []), ["Oolong, good pick.", "Sure.", "Sure."])
    with client() as c:
        c.post("/chat", json={"text": "I've been drinking oolong tea lately."})
        c.post("/chat", json={"text": "what's for dinner?"})
        assert "oolong tea" not in gateway.bodies[-1]  # fail closed while unknown
        time.sleep(1.4)
        c.post("/chat", json={"text": "and dessert?"})
        assert "oolong tea" in gateway.bodies[-1] and "what's for dinner?" in gateway.bodies[-1]


def test_errored_learning_fails_closed(make, monkeypatch):
    """Changed 2026-11-10 (pending rows, approved by Tanay): learning that errors twice leaves the exchange hidden
    and pending, so it never reaches a later prompt unclassified. Before, errored learning counted as finished."""
    gateway, _, _ = _slow(make, monkeypatch, SlowExtractor(0, error=RuntimeError("extractor blew up")),
                          ["Oolong, good pick.", "Sure."])
    with client() as c:
        c.post("/chat", json={"text": "I've been drinking oolong tea lately."})
        r = c.post("/chat", json={"text": "what's for dinner?"})
        assert r.status_code == 200 and "oolong tea" not in gateway.bodies[-1]
        rows = c.get("/history").json()
        assert [m["pending"] for m in rows if "oolong" in m["content"].lower()] == [True, True]
