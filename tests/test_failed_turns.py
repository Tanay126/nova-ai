# Synthetic data only. Decision F (2026-11-09): a failed or timed-out turn keeps his message and the failure line in
# the database and /history, hidden from every later prompt; the extractor never runs on it; nothing is written to
# memory; tool_log rows hold no content. The failure reply is built from what the turn actually changed.
import asyncio
import json

import httpx

from app import agent as agent_mod
from app import probe
from app.agent import FAILED_REPLY, FORGET_FAILED, REST_FAILED, TurnChanges, failure_reply, handle_turn
from app.llm import LLMReply, build_llm
from app.store import Store
from channels.base import IncomingMessage
from memory.learn import MemoryKeeper
from memory.store import MemoryStore
from tests.test_chat import _forget_setup
from tests.test_gateway_addons import FALLBACK, PRIMARY, assert_addons_off, gateway_env  # noqa: F401
from tests.test_timeouts import SlowGateway, clock  # noqa: F401
from tests.test_tools import NOW, RESULT_CANARY, canary_fn, make_tool
from tools.registry import Registry

ASKED = "synthetic-ask-4417: what's a good pasta for tonight?"


class RecordingGateway(SlowGateway):
    """SlowGateway that also keeps each chat request's body, decoded."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.bodies: list[str] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not any(t["function"]["name"] == "get_probe_value" for t in body.get("tools") or []):
            self.bodies.append(json.dumps(body, ensure_ascii=False))
        return await super().handler(request)


class RecordingExtractor:
    """An extractor that would write a memory if it ever ran."""
    provider, model = "fake", "fake-extractor"

    def __init__(self):
        self.calls = []

    async def chat(self, messages, tools=None):
        self.calls.append(messages)
        return LLMReply(text=json.dumps({"ops": [{"op": "add", "type": "preference", "source": "stated",
                                                 "content": "Likes pasta."}]}), provider="fake", model=self.model)


def _turn(llm, store, memory=None, text=ASKED):
    async def go():
        r = await handle_turn(IncomingMessage(channel="web", text=text, received_at=NOW), llm, store, memory)
        if r.memory_task:
            await r.memory_task
        return r
    return asyncio.run(go())


def test_a_failed_turn_is_kept_in_history_but_never_resent_and_nothing_is_learned(gateway_env, clock):  # noqa: F811
    gw = RecordingGateway(clock, {PRIMARY: [{"secs": 30, "do": "answer"}], FALLBACK: [{"secs": 30, "do": "answer"}]})
    llm, store = build_llm(transport=gw.transport), Store(":memory:")
    mem = MemoryStore(":memory:")
    extractor = RecordingExtractor()
    keeper = MemoryKeeper(mem, extractor)

    failed = _turn(llm, store, keeper)
    assert failed.reply == FAILED_REPLY["busy"] and failed.failed is not None
    assert extractor.calls == [] and mem.active(include_sensitive=True) == [] and mem.log() == []
    # /history still shows both; neither may go in a prompt
    assert [(m["role"], m["content"], m["hidden"]) for m in store.recent()] == [
        ("user", ASKED, 1), ("assistant", FAILED_REPLY["busy"], 1)]
    assert store.for_prompt() == []

    sent_before = len(gw.bodies)
    ok = asyncio.run(handle_turn(IncomingMessage(channel="web", text="hi again", received_at=NOW), llm, store))
    assert ok.reply == f"Answer from {PRIMARY}."
    next_request = gw.bodies[sent_before]
    assert "synthetic-ask-4417" not in next_request
    assert FAILED_REPLY["busy"] not in next_request and "gateway is busy" not in next_request
    assert "hi again" in next_request
    assert_addons_off(gw.requests)


def test_a_timed_out_tool_turn_writes_no_tool_content_and_no_memory(gateway_env, clock, monkeypatch):  # noqa: F811
    reg = Registry()
    reg.register(make_tool(canary_fn))
    monkeypatch.setattr(agent_mod, "REGISTRY", reg)
    monkeypatch.setattr(agent_mod, "enabled_tools", lambda text: ["lookup"])
    gw = RecordingGateway(clock, {}, default={"secs": 12, "do": "tool"})
    llm, store = build_llm(transport=gw.transport), Store(":memory:")
    asyncio.run(probe.refresh(llm))
    mem = MemoryStore(":memory:")
    extractor = RecordingExtractor()
    r = _turn(llm, store, MemoryKeeper(mem, extractor))
    assert r.model == "failed-deadline" and r.reply == FAILED_REPLY["deadline"]
    rows = store.tool_log()
    assert rows and RESULT_CANARY not in json.dumps(rows)  # metadata only, never the tool's result
    assert extractor.calls == [] and mem.active(include_sensitive=True) == []
    assert store.for_prompt() == []


def _snapshot(mem):
    return ([(m.id, m.type, m.source, m.content, m.sensitive) for m in mem.active(include_sensitive=True)],
            len(mem.log(1000)))


def test_a_failed_forget_leaves_every_memory_untouched():
    mem, keeper, chat, log = _forget_setup([])
    before = _snapshot(mem)

    class BrokenExtractor:
        provider, model = "fake", "broken"

        async def chat(self, messages, tools=None):
            from app.llm import LLMError
            raise LLMError("extractor down")
    keeper.llm = BrokenExtractor()
    r = _turn(chat, Store(":memory:"), keeper, text="forget my gym stuff")
    assert r.reply == FORGET_FAILED and r.forgot == 0
    assert _snapshot(mem) == before  # same memories, same text, nothing logged


# --- the failure reply says what actually changed ------------------------------------------------------------------

class DownLLM:
    provider, model = "fake", "down"

    async def chat(self, messages, tools=None):
        from app.llm import LLMError
        raise LLMError("gateway busy", kind="busy")


def test_forget_then_failure_confirms_the_forget_and_says_the_rest_failed():
    mem, keeper, _, _ = _forget_setup([{"op": "forget", "target": "m3"}])
    store = Store(":memory:")
    r = _turn(DownLLM(), store, keeper, text="forget my gym stuff and what should I cook tonight?")
    assert r.failed is not None and r.forgot == 3
    assert r.reply == ("Done, forgot 3 memories: Lifts at the campus; Usually busy Monday, Wednesday; plus 1 private "
                       f"one. {REST_FAILED}")
    assert "Nothing was changed" not in r.reply and "knee" not in r.reply
    assert [m.content for m in mem.active(include_sensitive=True)] == ["Studies industrial design."]
    assert store.for_prompt() == [] and len(store.recent()) == 2


def test_forget_only_needs_no_model_and_cannot_fail_on_it():
    mem, keeper, _, _ = _forget_setup([{"op": "forget", "target": "m3"}])
    r = _turn(DownLLM(), Store(":memory:"), keeper, text="forget my gym stuff")
    assert r.failed is None and r.reply.startswith("Done, forgot 3 memories") and REST_FAILED not in r.reply


def test_failure_with_nothing_changed_says_so_only_then():
    mem, keeper, _, _ = _forget_setup([])  # the forget matches nothing
    r = _turn(DownLLM(), Store(":memory:"), keeper, text="forget what I said about Sam, and what's a good gift?")
    assert r.reply == FAILED_REPLY["busy"] and "Nothing was changed." in r.reply
    assert len(mem.active(include_sensitive=True)) == 4


def test_failure_reply_never_claims_nothing_changed_when_something_did():
    assert "Nothing was changed" in failure_reply("deadline", TurnChanges())
    changed = failure_reply("deadline", TurnChanges(memories_changed=1))
    assert "Nothing was changed" not in changed and changed.startswith("That took too long")
    assert failure_reply("busy", TurnChanges(memories_changed=2, forget_confirmation="Done, forgot 2 memories: a; b.")) \
        == f"Done, forgot 2 memories: a; b. {REST_FAILED}"
