# Synthetic data only. Pending rows (approved by Tanay 2026-11-10): his message and the reply are stored hidden and
# pending, and unhidden only after learning finishes without hiding them. A crash mid-turn, or learning that fails
# twice, leaves them hidden (fail closed) and marked pending in /history; startup doesn't process them.
import asyncio
import json
import sqlite3
from datetime import datetime

import httpx
import pytest
from cryptography.fernet import Fernet

from app import agent as agent_mod
from app.agent import handle_turn
from app.llm import LLMError, LLMReply, build_llm
from app.main import history
from app.store import Store
from channels.base import IncomingMessage
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import MemoryStore
from tests.test_gateway_addons import PRIMARY, Gateway, gateway_env  # noqa: F401 (fixture)
from tests.test_golden_prompt import FIXED_NOW, GOLDEN, frozen  # noqa: F401 (fixture)
from tests.test_hidden_messages import RecordingGateway

SAID = "synthetic-7731: I've been drinking oolong tea lately."
REPLIED = "Oolong, good pick."
NEXT = "what's for dinner?"


class Crash(BaseException):
    """Stands in for the process dying: not an Exception, so nothing in the turn catches it."""


class CrashingLLM:
    provider, model = "fake", "fake-crash"

    async def chat(self, messages, tools=None):
        raise Crash


class Extractor:
    """ops: what each call returns; an exception instance is raised instead."""

    def __init__(self, *outputs):
        self.outputs, self.calls = list(outputs), 0

    async def chat(self, messages, tools=None):
        self.calls += 1
        out = self.outputs.pop(0) if self.outputs else []
        if isinstance(out, BaseException):
            raise out
        return LLMReply(text=json.dumps({"ops": out}), provider="fake", model="fake-1")


def _keeper(*outputs):
    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    ex = Extractor(*outputs)
    return MemoryKeeper(mem, ex, Recaller(mem, None)), ex, mem


def _turn(llm, store, memory=None, text=SAID, wait=True):
    async def go():
        r = await handle_turn(IncomingMessage(channel="web", text=text, received_at=datetime.now()), llm, store,
                              memory)
        if wait and r.memory_task:
            await r.memory_task
        return r
    return asyncio.run(go())


def _rows(store):
    return {m["content"]: (m["hidden"], m["pending"]) for m in store.recent(50)}


@pytest.fixture(autouse=True)
def _reset_counter():
    agent_mod.LEARNING["failed_hidden"] = 0
    yield


# (a) the process dies after his message is stored, before the model call
def test_crash_before_the_model_call_leaves_his_message_hidden_and_pending(tmp_path):
    db = tmp_path / "nova.db"
    with pytest.raises(Crash):
        _turn(CrashingLLM(), Store(db))
    restarted = Store(db)  # startup: nothing processes the pending row
    assert _rows(restarted) == {SAID: (1, 1)}
    assert [(m["content"], m["pending"]) for m in history(50, restarted)] == [(SAID, True)]
    gw = RecordingGateway(["Pasta."])
    _turn(gw.llm(), restarted, text=NEXT)
    assert "synthetic-7731" not in gw.bodies[-1] and NEXT in gw.bodies[-1]


# (b) the process dies after the reply is stored, before learning finishes
def test_crash_before_learning_leaves_both_rows_out_of_the_next_prompt(tmp_path):
    db = tmp_path / "nova.db"
    keeper, _, _ = _keeper(Crash())
    gw = RecordingGateway([REPLIED])
    with pytest.raises(Crash):
        _turn(gw.llm(), Store(db), keeper)
    restarted = Store(db)
    assert _rows(restarted) == {SAID: (1, 1), REPLIED: (1, 1)}
    assert [(m["content"], m["pending"]) for m in history(50, restarted)] == [(SAID, True), (REPLIED, True)]
    keeper2, _, _ = _keeper([])
    _turn(gw.llm(), restarted, keeper2, text=NEXT)
    assert "synthetic-7731" not in gw.bodies[-1] and REPLIED not in gw.bodies[-1]
    assert _rows(restarted)[SAID] == (1, 1)  # still pending: a later turn never settles someone else's exchange


# (c) a normal turn: once learning is done both rows are in the next prompt, and the bytes equal the golden file
class GoldenGateway(Gateway):
    def handler(self, request):
        body = json.loads(request.content)
        if body.get("model") == PRIMARY and not body.get("response_format"):
            self.requests.append({"path": request.url.path, "model": PRIMARY, "headers": dict(request.headers),
                                  "content": request.content})
            return httpx.Response(200, json={"choices": [{"message": {
                "content": "Good luck with it. Want to run through it Wednesday night?"}}]})
        return super().handler(request)


def test_normal_turn_settles_after_learning_and_the_next_request_is_golden(frozen):  # noqa: F811
    gw = GoldenGateway()
    store = Store(":memory:")
    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    keeper = MemoryKeeper(mem, build_llm(background=True, format="json", transport=gw.transport), Recaller(mem, None))
    llm = build_llm(transport=gw.transport)

    async def go():
        r = await handle_turn(IncomingMessage(channel="web", text="I have a design crit Thursday.",
                                              received_at=FIXED_NOW), llm, store, keeper)
        assert _rows(store)["I have a design crit Thursday."] == (1, 1)  # pending until learning is done
        await r.memory_task
        assert set(_rows(store).values()) == {(0, 0)}
        r2 = await handle_turn(IncomingMessage(channel="web", text="what does my week look like?",
                                               received_at=FIXED_NOW), llm, store, keeper)
        await r2.memory_task
    asyncio.run(go())
    chat = [r["content"] for r in gw.requests if r["path"].endswith("/chat/completions") and r["model"] == PRIMARY]
    assert chat[-1] == (GOLDEN / "no_memory.request.json").read_bytes()


# (d) learning fails: retried once, then the exchange stays hidden and is counted
def test_learning_that_fails_twice_keeps_the_exchange_hidden_and_counts_it(tmp_path):
    keeper, ex, mem = _keeper(LLMError("down"), LLMError("down"))
    gw = RecordingGateway([REPLIED, "Pasta."])
    store = Store(tmp_path / "nova.db")
    _turn(gw.llm(), store, keeper)
    assert ex.calls == 2 and agent_mod.LEARNING["failed_hidden"] == 1
    assert _rows(store) == {SAID: (1, 1), REPLIED: (1, 1)}
    _turn(gw.llm(), store, keeper, text=NEXT)
    assert "synthetic-7731" not in gw.bodies[-1]


def test_learning_that_fails_once_then_succeeds_settles(tmp_path):
    keeper, ex, _ = _keeper(LLMError("down"), [])
    gw = RecordingGateway([REPLIED, "Pasta."])
    store = Store(tmp_path / "nova.db")
    _turn(gw.llm(), store, keeper)
    assert ex.calls == 2 and agent_mod.LEARNING["failed_hidden"] == 0
    assert _rows(store) == {SAID: (0, 0), REPLIED: (0, 0)}
    _turn(gw.llm(), store, keeper, text=NEXT)
    assert "synthetic-7731" in gw.bodies[-1] and REPLIED in gw.bodies[-1]


# (e) no learning (evals): settled right after the reply is stored
def test_without_learning_the_exchange_is_settled_at_once():
    gw = RecordingGateway([REPLIED, "Pasta."])
    store = Store(":memory:")
    r = _turn(gw.llm(), store, None)
    assert r.memory_task is None and _rows(store) == {SAID: (0, 0), REPLIED: (0, 0)}
    _turn(gw.llm(), store, None, text=NEXT)
    assert "synthetic-7731" in gw.bodies[-1] and REPLIED in gw.bodies[-1]


# (f) an older database gets the column; its rows count as classified
@pytest.mark.parametrize("old_schema", [
    "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL, content TEXT NOT NULL, "
    "channel TEXT NOT NULL, created_at TEXT NOT NULL, trace_id TEXT, provider TEXT, model TEXT, input_tokens INTEGER, "
    "output_tokens INTEGER, latency_ms INTEGER, hidden INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL, content TEXT NOT NULL, "
    "channel TEXT NOT NULL, created_at TEXT NOT NULL, trace_id TEXT, provider TEXT, model TEXT, input_tokens INTEGER, "
    "output_tokens INTEGER, latency_ms INTEGER)",
])
def test_migration_on_an_older_database(tmp_path, old_schema):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(old_schema)
    conn.execute("INSERT INTO messages (role, content, channel, created_at) VALUES ('user', 'old hello', 'web', 'x')")
    conn.commit()
    conn.close()
    store = Store(db)
    assert [(m["content"], m["hidden"], m["pending"]) for m in store.for_prompt()] == [("old hello", 0, 0)]
    assert history(50, store)[0]["pending"] is False


# (g) the forget and sensitive paths
def test_sensitive_learning_hides_for_good():
    sensitive_add = {"op": "add", "type": "person", "content": "His made-up cousin Zed is in rehab.",
                     "source": "stated", "entities": ["Zed"], "sensitive": True, "asked_to_remember": True}
    keeper, _, _ = _keeper([sensitive_add])
    gw = RecordingGateway([REPLIED, "Pasta."])
    store = Store(":memory:")
    _turn(gw.llm(), store, keeper)
    assert _rows(store) == {SAID: (1, 0), REPLIED: (1, 0)}  # hidden for good, no longer pending
    _turn(gw.llm(), store, keeper, text=NEXT)
    assert "synthetic-7731" not in gw.bodies[-1]


def test_hide_all_while_pending_means_learning_cannot_unhide_it():
    store = Store(":memory:")
    a = store.add_pending("user", SAID, "web")
    b = store.add_pending("assistant", REPLIED, "web")
    assert store.hide_all() == 2  # e.g. a memory was just made sensitive on the memory page
    assert store.settle([a, b]) == 0  # learning finishing later changes nothing
    assert _rows(store) == {SAID: (1, 0), REPLIED: (1, 0)}


@pytest.mark.parametrize("ops,expect", [
    ([{"op": "forget", "target": "m1"}], (1, 0)),  # something went: the reply names it, both hidden for good
    ([], (0, 0)),  # nothing matched: settled
])
def test_forget_only_turn_is_settled_or_hidden(ops, expect):
    keeper, _, mem = _keeper(ops)
    mem.add("profile", "Lifts at the campus gym.", source="stated", actor="test")
    store = Store(":memory:")
    r = _turn(RecordingGateway([]).llm(), store, keeper, text="forget my gym stuff")
    assert r.model == "forget-confirmation"
    assert set(_rows(store).values()) == {expect}


def test_forget_whose_extractor_fails_stays_hidden_and_pending():
    keeper, _, _ = _keeper(LLMError("down"))
    store = Store(":memory:")
    r = _turn(RecordingGateway([]).llm(), store, keeper, text="forget my gym stuff")
    assert r.reply == agent_mod.FORGET_FAILED
    assert set(_rows(store).values()) == {(1, 1)} and agent_mod.LEARNING["failed_hidden"] == 1


def test_failed_turn_keeps_decision_f():
    store = Store(":memory:")
    keeper, ex, _ = _keeper([])

    class Down:
        provider, model = "fake", "down"

        async def chat(self, messages, tools=None):
            raise LLMError("gateway down")
    r = _turn(Down(), store, keeper)
    assert r.failed is not None and ex.calls == 0
    assert set(_rows(store).values()) == {(1, 0)}  # his message and the failure line: hidden, not pending


def test_failed_forget_is_not_retried_and_fails_closed():
    """Decided 2026-11-10: no automatic retry on a failed forget. The memory stays, the reply says nothing was
    removed, both messages stay hidden and pending, and /health counts it."""
    from fastapi.testclient import TestClient

    from app.main import app
    keeper, ex, mem = _keeper(LLMError("down"), [{"op": "forget", "target": "m1"}])  # a retry would succeed
    gym = mem.add("profile", "Lifts at the campus gym.", source="stated", actor="test")
    store = Store(":memory:")
    before = TestClient(app).get("/health").json()["learning"]["failed_hidden"]
    r = _turn(RecordingGateway([]).llm(), store, keeper, text="forget my gym stuff")
    assert ex.calls == 1  # not retried
    assert [m.id for m in mem.active(include_sensitive=True)] == [gym.id]  # the memory is still active
    assert r.reply == agent_mod.FORGET_FAILED and "nothing was removed" in r.reply and r.forgot == 0
    assert _rows(store) == {"forget my gym stuff": (1, 1), r.reply: (1, 1)}  # hidden and pending
    assert TestClient(app).get("/health").json()["learning"]["failed_hidden"] == before + 1
