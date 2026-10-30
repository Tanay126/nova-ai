# Synthetic data only. The extractor's output is faked; these test the rules code enforces on it.
import asyncio
import json

import pytest
from cryptography.fernet import Fernet

from app.llm import LLMError, LLMReply
from memory.learn import MemoryKeeper
from memory.store import INFERRED_MAX_CONFIDENCE, MemoryStore


class ScriptedLLM:
    """Returns the queued JSON replies in order and keeps every prompt it was sent."""

    def __init__(self, *replies, delay: float = 0, error: str | None = None):
        self.replies, self.delay, self.error, self.prompts = list(replies), delay, error, []

    async def chat(self, messages, tools=None):
        self.prompts.append(messages[0]["content"])
        await asyncio.sleep(self.delay)
        if self.error:
            raise LLMError(self.error)
        r = self.replies.pop(0)
        return LLMReply(text=r if isinstance(r, str) else json.dumps({"ops": r}))


def keeper(*replies, **kw) -> MemoryKeeper:
    return MemoryKeeper(MemoryStore(":memory:", key=Fernet.generate_key().decode()), ScriptedLLM(*replies, **kw))


def learn(k: MemoryKeeper, text: str, reply: str = "Noted."):
    return asyncio.run(k.learn(text, reply, message_id=1))


def contents(k: MemoryKeeper, sensitive=False) -> list[str]:
    return [m.content for m in k.store.active(include_sensitive=sensitive)]


VEG = "heads up, I'm vegetarian now, and I don't eat eggs or onion either"


def test_restriction_kept_in_his_words():
    k = keeper([{"op": "add", "type": "preference", "source": "stated", "content": "Is vegetarian, no eggs or onion.",
                 "restriction": True, "quote": "I'm vegetarian now, and I don't eat eggs or onion either"}])
    res = learn(k, VEG)
    assert res.skipped == []
    (m,) = k.store.active()
    assert "I'm vegetarian now, and I don't eat eggs or onion either" in m.content


def test_restriction_never_shrunk():
    # the model quotes only part of the sentence; code widens it back to his whole sentence
    k = keeper([{"op": "add", "type": "preference", "source": "stated", "content": "Is vegetarian.",
                 "restriction": True, "quote": "I'm vegetarian"}])
    learn(k, VEG)
    (m,) = k.store.active()
    assert "eggs" in m.content and "onion" in m.content


def test_restriction_never_expanded():
    # an assumed list ("no meat, fish or dairy") isn't his words, so it's refused
    k = keeper([{"op": "add", "type": "preference", "source": "stated", "content": "No meat, fish or dairy.",
                 "restriction": True, "quote": "no meat, fish or dairy"}])
    res = learn(k, VEG)
    assert contents(k) == [] and "isn't his exact words" in res.skipped[0]


def test_restriction_without_quote_refused():
    k = keeper([{"op": "add", "type": "preference", "source": "stated", "content": "Vegetarian.",
                 "restriction": True}])
    assert "exact words" in learn(k, VEG).skipped[0]


def test_inferred_preference_becomes_capped_observation():
    k = keeper([{"op": "add", "type": "preference", "source": "inferred", "confidence": 0.9,
                 "content": "Likes sushi."}])
    learn(k, "had sushi for lunch, it was good")
    (m,) = k.store.active()
    assert (m.type, m.source, m.confidence) == ("observation", "inferred", INFERRED_MAX_CONFIDENCE)


def test_sensitive_needs_explicit_ask_and_is_encrypted():
    op = {"op": "add", "type": "person", "source": "stated", "content": "His friend Robin is in debt.",
          "sensitive": True, "entities": ["Robin"]}
    k = keeper([op], [{**op, "asked_to_remember": True}])
    assert "didn't ask" in learn(k, "Robin's in a lot of debt").skipped[0]
    assert contents(k, sensitive=True) == []
    learn(k, "please remember Robin's in a lot of debt")
    assert contents(k, sensitive=True) == ["His friend Robin is in debt."] and contents(k) == []


def test_sensitive_memories_never_shown_to_extractor():
    k = keeper([], [])
    k.store.add("person", "His friend Robin is in debt.", source="stated", actor="user", sensitive=True)
    k.store.add("profile", "Studies industrial design.", source="stated", actor="extractor")
    learn(k, "hi")
    prompt = k.llm.prompts[0]
    assert "Robin" not in prompt and "debt" not in prompt and "industrial design" in prompt


def test_update_forget_and_derived_refs():
    k = keeper(
        [{"op": "add", "type": "profile", "source": "stated", "content": "Lifts at the campus gym at 7am."},
         {"op": "add", "type": "observation", "source": "inferred", "content": "Is up early.",
          "derived_from": ["n0"]},
         {"op": "add", "type": "profile", "source": "stated", "content": "Lives in Riverton."}],
        [{"op": "update", "target": "m1", "content": "Lives in Lakeview.", "source": "stated"}],
        [{"op": "forget", "target": "m3"}],  # newest first: m1 Lakeview, m2 up early, m3 gym
    )
    learn(k, "I lift at the campus gym at 7am. I live in Riverton")
    learn(k, "I moved to Lakeview")
    assert set(contents(k)) == {"Lives in Lakeview.", "Is up early.", "Lifts at the campus gym at 7am."}
    res = learn(k, "forget my gym stuff")
    assert contents(k) == ["Lives in Lakeview."]
    assert res.applied[0].startswith("forget ") and res.applied[0].count(",") == 1  # gym + derived


def test_bad_output_and_refs_change_nothing():
    k = keeper("not json", [{"op": "forget", "target": "m9"}, {"op": "add", "type": "rumour", "content": "x"},
                            {"op": "add", "type": "observation", "source": "inferred", "content": "y",
                             "derived_from": ["m7"]}, "junk"])
    assert learn(k, "hi").skipped == ["extractor gave unreadable output"]
    res = learn(k, "hi")
    assert contents(k) == [] and len(res.skipped) == 4


def test_duplicate_add_skipped():
    op = {"op": "add", "type": "profile", "source": "stated", "content": "Studies industrial design."}
    k = keeper([op], [op])
    learn(k, "I study industrial design")
    assert "already known" in learn(k, "yeah, industrial design").skipped[0]


def test_extractor_failure_is_readable():
    k = keeper(error="gateway down")
    assert learn(k, "hi").skipped == ["extractor failed: gateway down"]


def test_overlapping_turns_are_serialised_and_never_half_written():
    batch = [{"op": "add", "type": "profile", "source": "stated", "content": f"Fact {i}."} for i in range(3)]
    k = keeper(batch, [], delay=0.02)
    seen = []

    async def reader():
        for _ in range(20):
            seen.append(len(k.store.active()))
            await asyncio.sleep(0.003)

    async def go():
        first = asyncio.create_task(k.learn("I have three facts", "Ok."))
        second = asyncio.create_task(k.learn("next message", "Sure."))  # arrives before the first finishes
        await asyncio.gather(first, second, reader())

    asyncio.run(go())
    assert set(seen) <= {0, 3}  # never a partial batch
    assert "Fact 0." in k.llm.prompts[1]  # the second extraction saw the first one's result


def test_restriction_flag_and_due_date_are_stored():
    k = keeper([{"op": "add", "type": "preference", "source": "stated", "content": "Doesn't eat mushrooms.",
                 "restriction": True, "quote": "I don't eat mushrooms"},
                {"op": "add", "type": "commitment", "source": "stated", "content": "Has a studio review.",
                 "due": "2026-10-31T10:00"}])
    learn(k, "I don't eat mushrooms. studio review friday at 10")
    by_type = {m.type: m for m in k.store.active()}
    assert by_type["preference"].restriction and not by_type["commitment"].restriction
    assert by_type["commitment"].due_at == "2026-10-31T10:00"


def test_bad_due_date_drops_the_date_not_the_memory():
    k = keeper([{"op": "add", "type": "commitment", "source": "stated", "content": "Has a studio review.",
                 "due": "friday-ish"}])
    res = learn(k, "studio review friday-ish")
    assert res.skipped == []
    (m,) = k.store.active()
    assert m.due_at is None


def test_extractor_is_told_the_date():
    k = keeper([])
    learn(k, "hi")
    assert "Right now: " in k.llm.prompts[0] and "{now}" not in k.llm.prompts[0]
