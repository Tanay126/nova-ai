import pytest
from fastapi.testclient import TestClient

from app.llm import LLMError, LLMReply
from app.main import app, get_llm, get_memory, get_store
from app.store import Store
from memory.learn import MemoryKeeper
from memory.store import MemoryStore


class FakeLLM:
    def __init__(self, reply="Anytime.", error=None):
        self.reply, self.error, self.calls = reply, error, []

    async def chat(self, messages, tools=None):
        self.calls.append(messages)
        if self.error:
            raise LLMError(self.error)
        return LLMReply(text=self.reply, input_tokens=50, output_tokens=2, provider="fake", model="fake-1")


@pytest.fixture
def setup():
    store, llm = Store(":memory:"), FakeLLM()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_llm] = lambda: llm
    keeper = MemoryKeeper(MemoryStore(":memory:"), FakeLLM(reply='{"ops": []}'))  # no real extractor calls
    app.dependency_overrides[get_memory] = lambda: keeper
    yield TestClient(app), store, llm
    app.dependency_overrides.clear()


def test_chat_replies_and_stores_both_sides(setup):
    client, store, _ = setup
    r = client.post("/chat", json={"text": "thanks man"})
    assert r.status_code == 200
    assert r.json()["reply"] == "Anytime."
    msgs = store.recent()
    assert [(m["role"], m["content"]) for m in msgs] == [("user", "thanks man"), ("assistant", "Anytime.")]
    assert msgs[1]["output_tokens"] == 2 and msgs[1]["provider"] == "fake"


def test_second_turn_sees_first(setup):
    client, _, llm = setup
    client.post("/chat", json={"text": "I have an interview Friday"})
    client.post("/chat", json={"text": "what day is it again?"})
    contents = [m["content"] for m in llm.calls[1]]
    assert "I have an interview Friday" in contents and "Anytime." in contents
    assert llm.calls[1][0]["role"] == "system"


def test_model_down_gives_503_with_readable_message(setup):
    client, store, llm = setup
    llm.error = "Can't reach Ollama. Is `ollama serve` running?"
    r = client.post("/chat", json={"text": "hello?"})
    assert r.status_code == 503 and "ollama serve" in r.json()["detail"]
    assert [m["role"] for m in store.recent()] == ["user"]  # his message isn't lost


@pytest.mark.parametrize("text", ["", "   "])
def test_empty_message_rejected(setup, text):
    assert setup[0].post("/chat", json={"text": text}).status_code == 422


def test_history_and_web_page(setup):
    client, _, _ = setup
    client.post("/chat", json={"text": "hi"})
    assert [m["role"] for m in client.get("/history").json()] == ["user", "assistant"]
    page = client.get("/")
    assert page.status_code == 200 and "NOVA" in page.text


def test_recalled_memories_reach_the_system_prompt_and_sensitive_ones_dont():
    import asyncio
    from datetime import datetime

    from cryptography.fernet import Fernet

    from app.agent import handle_turn
    from channels.base import IncomingMessage
    from memory.recall import Recaller

    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    mem.add("preference", "Doesn't eat mushrooms.", source="stated", actor="test", restriction=True)
    mem.add("person", "His roommate has panic attacks.", source="stated", actor="test", sensitive=True)
    keeper = MemoryKeeper(mem, FakeLLM(reply='{"ops": []}'), Recaller(mem, None))
    llm = FakeLLM()
    msg = IncomingMessage(channel="test", text="plan a dinner party", received_at=datetime.now())
    r = asyncio.run(handle_turn(msg, llm, Store(":memory:"), keeper))
    system = llm.calls[0][0]["content"]
    assert "- Doesn't eat mushrooms." in system and "panic" not in system
    assert r.recalled == [("core", "Doesn't eat mushrooms.")]
