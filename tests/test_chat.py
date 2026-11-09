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


def test_model_down_gives_a_plain_message_that_says_what_failed(setup):
    client, store, llm = setup
    llm.error = "Can't reach Ollama. Is `ollama serve` running?"
    r = client.post("/chat", json={"text": "hello?"})
    assert r.status_code == 200
    assert r.json()["reply"] == ("I couldn't reach the model I use to answer, so I couldn't reply. Nothing was "
                                 "changed. Try again in a minute.")
    assert r.json()["model"] == "failed-unreachable"
    msgs = store.recent()
    assert [m["role"] for m in msgs] == ["user", "assistant"]  # his message isn't lost
    # decision F (2026-11-09): neither his unanswered message nor the failure line goes in a later prompt
    assert store.for_prompt() == []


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


# --- forget confirmations (synthetic data only) ---

class OrderedLLM:
    """Records the order of calls across the extractor and the chat model."""

    def __init__(self, log, name, reply):
        self.log, self.name, self.reply, self.calls = log, name, reply, []

    async def chat(self, messages, tools=None):
        self.log.append(self.name)
        self.calls.append(messages)
        return LLMReply(text=self.reply, provider="fake", model="fake-1")


def _forget_setup(extractor_reply):
    import json

    from cryptography.fernet import Fernet

    from memory.recall import Recaller

    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    gym = mem.add("profile", "Lifts at the campus gym Monday, Wednesday and Friday at 7am.", source="stated",
                  actor="test", entities=["campus gym"])
    mem.add("observation", "Usually busy Monday, Wednesday and Friday mornings.", source="inferred", actor="test",
            derived_from=[gym.id])
    mem.add("episode", "Hurt his knee lifting at the gym.", source="stated", actor="test", sensitive=True,
            derived_from=[gym.id])
    mem.add("profile", "Studies industrial design.", source="stated", actor="test")
    log = []
    extractor = OrderedLLM(log, "extract", json.dumps({"ops": extractor_reply}))
    chat = OrderedLLM(log, "chat", "Done, the gym stuff's gone.")
    return mem, MemoryKeeper(mem, extractor, Recaller(mem, None)), chat, log


def _turn(keeper, chat, text):
    import asyncio
    from datetime import datetime

    from app.agent import handle_turn
    from channels.base import IncomingMessage

    async def go():
        r = await handle_turn(IncomingMessage(channel="test", text=text, received_at=datetime.now()), chat,
                              Store(":memory:"), keeper)
        if r.memory_task:
            await r.memory_task
        return r
    return asyncio.run(go())


def _page_on(monkeypatch, on=True):
    from app import config
    monkeypatch.setenv("NOVA_LOCAL_UI", "1" if on else "0")
    monkeypatch.setattr(config, "in_container", lambda: False)
    config.get_settings.cache_clear()


MIXED = "forget my gym stuff and what should I cook tonight?"  # a forget plus another request: the model replies


def test_forget_runs_before_the_reply_and_the_reply_is_told_what_went(monkeypatch):
    _page_on(monkeypatch)
    # newest first, sensitive never shown: m1 = industrial design, m2 = busy mornings, m3 = gym
    mem, keeper, chat, log = _forget_setup([{"op": "forget", "target": "m3"}])
    r = _turn(keeper, chat, MIXED)
    assert log == ["extract", "chat"]  # learned first, then replied; no second extraction after the reply
    system = chat.calls[0][0]["content"]
    assert "Just now you forgot 3 memories" in system
    assert "undo it on the memory page for 7 days" in system  # the page is on, so undo is reachable
    assert "(Lifts at the campus; Usually busy Monday, Wednesday;" in system  # no stored label: first 4 words
    assert "plus 1 private one" in system and "knee" not in system  # sensitive: counted, never named
    assert "Lifts at the campus gym" not in system.split("Relevant memories:")[1].split("This turn:")[0]  # not recalled
    assert r.forgot == 3 and r.reply == "Done, the gym stuff's gone."
    assert [m.content for m in mem.active(include_sensitive=True)] == ["Studies industrial design."]


@pytest.mark.parametrize("why", ["flag off", "in a container"])
def test_forget_note_says_nothing_about_undo_when_the_page_is_off(monkeypatch, why):
    from app import config
    _page_on(monkeypatch, on=why != "flag off")
    if why == "in a container":
        monkeypatch.setattr(config, "in_container", lambda: True)
    mem, keeper, chat, log = _forget_setup([{"op": "forget", "target": "m3"}])
    _turn(keeper, chat, MIXED)
    note = chat.calls[0][0]["content"].split("This turn:")[1]
    assert "Just now you forgot 3 memories" in note
    assert "undo" not in note.lower() and "memory page" not in note.lower()


def test_mixed_forget_that_matches_nothing_says_so():
    mem, keeper, chat, log = _forget_setup([])
    r = _turn(keeper, chat, "can you forget what I said about Sam, and what's a good gift for him?")
    assert "nothing you remember matched it" in chat.calls[0][0]["content"]
    assert "undo" not in chat.calls[0][0]["content"]  # nothing went, so nothing to undo
    assert r.forgot == 0 and len(mem.active(include_sensitive=True)) == 4


# --- a message that is only a forget request gets a reply built in code ---

def test_forget_only_reply_is_built_in_code(monkeypatch):
    _page_on(monkeypatch)
    mem, keeper, chat, log = _forget_setup([{"op": "forget", "target": "m3"}])
    r = _turn(keeper, chat, "forget my gym stuff")
    assert log == ["extract"] and chat.calls == []  # no model call for the reply
    assert r.reply == ("Done, forgot 3 memories: Lifts at the campus; Usually busy Monday, Wednesday; plus 1 private "
                       "one. You can undo this on the memory page for 7 days.")
    assert "gym Monday" not in r.reply and "…" not in r.reply  # fallback labels: 4 words, no ellipsis
    assert "knee" not in r.reply and "?" not in r.reply and r.forgot == 3
    assert (r.provider, r.model) == ("nova", "forget-confirmation")


def test_forget_only_reply_has_no_undo_sentence_when_the_page_is_off(monkeypatch):
    _page_on(monkeypatch, on=False)
    mem, keeper, chat, log = _forget_setup([{"op": "forget", "target": "m3"}])
    r = _turn(keeper, chat, "Forget my gym stuff.")
    assert r.reply.endswith("plus 1 private one.") and "undo" not in r.reply.lower()


def test_forget_only_that_matches_nothing_says_so_without_the_model():
    mem, keeper, chat, log = _forget_setup([])
    r = _turn(keeper, chat, "can you forget what I said about Sam?")
    assert r.reply == "Nothing I remember matched that, so nothing was removed." and chat.calls == []


def test_sensitive_only_forget_reply_never_contains_the_text(monkeypatch):
    from app.agent import forget_reply
    from memory.learn import LearnResult
    _page_on(monkeypatch)
    mem, keeper, chat, log = _forget_setup([])
    knee = next(m for m in mem.active(include_sensitive=True) if m.sensitive)
    text, n = forget_reply(keeper, LearnResult(applied=[f"forget {knee.id}"]))
    assert text == "Done, forgot 1 private memory. You can undo this on the memory page for 7 days." and n == 1
    assert "knee" not in text.lower() and "gym" not in text.lower()


def test_forget_reply_names_at_most_four_then_counts_the_rest(monkeypatch):
    from app.agent import forget_reply
    from memory.learn import LearnResult
    _page_on(monkeypatch)
    mem, keeper, chat, log = _forget_setup([])
    extra = [mem.add("episode", f"Day {i} of challenge week: went to the made-up Ironbark gym.",
                     source="stated", actor="test") for i in range(1, 6)]
    knee = next(m for m in mem.active(include_sensitive=True) if m.sensitive)
    text, n = forget_reply(keeper, LearnResult(applied=["forget " + ",".join([m.id for m in extra] + [knee.id])]))
    assert n == 6 and text.startswith("Done, forgot 6 memories: Day 1 of challenge;")
    assert [f"Day {i} of" in text for i in range(1, 6)] == [True] * 4 + [False]  # 4 named
    assert "week" not in text and "Ironbark" not in text  # fallback labels cut at 4 words
    assert text.endswith("; and 1 more; plus 1 private one. You can undo this on the memory page for 7 days.")
    assert "knee" not in text and "?" not in text


@pytest.mark.parametrize("text, only", [
    ("forget my gym stuff", True), ("Forget that.", True), ("can you forget what I said about Sam?", True),
    ("please just forget the gym thing", True),
    ("forget my gym stuff and what should I cook tonight?", False), ("forget that, how's the weather?", False),
    ("Forget the gym. Also plan my week", False), ("I always forget my keys", False),
    ("don't forget I have a crit tomorrow", False),
])
def test_only_forget_pattern(text, only):
    from app.agent import only_forget
    assert only_forget(text) is only


def test_ordinary_forget_wording_does_not_trigger_it():
    for text in ["I always forget my keys", "don't forget I have a crit tomorrow"]:
        mem, keeper, chat, log = _forget_setup([])
        _turn(keeper, chat, text)
        assert log == ["chat", "extract"]  # normal order: reply first, learn after
        assert "This turn:" not in chat.calls[0][0]["content"]
