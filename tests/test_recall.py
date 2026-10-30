# Synthetic data only. Recall with a fake embedder: each topic is one vector dimension.
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from cryptography.fernet import Fernet

from app.llm import LLMError
from memory.recall import CORE_MAX, RECALL_LIMIT, SIMILAR_MAX, UPCOMING_MAX, Recaller
from memory.store import MemoryStore

TOPICS = [("dinner", "cook", "menu", "food", "eat"), ("python", "code", "list"),
          ("neighbourhood", "lakeview", "area"), ("roommate",), ("gym", "run"), ("cat", "pet")]
NOW = datetime(2026, 10, 29, 15, 0, tzinfo=ZoneInfo("America/Phoenix"))


class TopicEmbedder:
    """Dimension i counts words from TOPICS[i]; the last one keeps every vector non-zero."""

    def __init__(self, model="fake-embed-1", fail=False):
        self.model, self.fail, self.calls = model, fail, []

    async def embed(self, texts):
        self.calls.append(list(texts))
        if self.fail:
            raise LLMError("The asu gateway is rate-limiting us. Try again shortly.")
        return [[float(sum(w in t.lower() for w in ws)) for ws in TOPICS] + [0.05] for t in texts]


@pytest.fixture
def mem():
    m = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    yield m
    m.close()


def recall(mem, embedder, text):
    return asyncio.run(Recaller(mem, embedder).recall(text, NOW))


def add(mem, content, type="episode", source="stated", **kw):
    return mem.add(type, content, source=source, actor="test", **kw)


def test_core_restriction_always_included_even_when_unrelated(mem):
    veg = add(mem, "Is vegetarian (his words: \"I'm vegetarian\").", type="preference", restriction=True)
    for i in range(30):
        add(mem, f"Went to the gym on day {i}.")
    res = recall(mem, TopicEmbedder(), "how do I turn a list into a set in python?")
    assert res.items[0].memory.id == veg.id and res.items[0].why == "core"


def test_core_is_capped_restrictions_first_and_counts_inside_the_limit(mem):
    for i in range(8):
        add(mem, f"Likes thing {i}.", type="preference")
    r1 = add(mem, "Doesn't eat mushrooms.", type="preference", restriction=True)
    r2 = add(mem, "Won't drive at night.", type="profile", restriction=True)
    add(mem, "Usually skips breakfast.", type="observation", source="inferred")  # inferred: never core
    for i in range(20):
        add(mem, f"Theo said thing {i}.", type="person", entities=["Theo"])
    res = recall(mem, TopicEmbedder(), "what's Theo up to?")
    core = [r.memory for r in res.items if r.why == "core"]
    assert len(core) == CORE_MAX
    assert {m.id for m in core[:2]} == {r1.id, r2.id}
    assert all(m.source == "stated" and m.type in ("profile", "preference") for m in core)
    assert len(res.items) == RECALL_LIMIT


def test_upcoming_commitments_included_soonest_first_and_capped(mem):
    late = add(mem, "Dentist appointment.", type="commitment", due_at="2026-11-30")  # too far out
    overdue = add(mem, "Return the library books.", type="commitment", due_at="2026-10-27")
    soon = add(mem, "Studio review.", type="commitment", due_at="2026-10-31T10:00")
    tomorrow = add(mem, "Call Ava.", type="commitment", due_at="2026-10-30")
    add(mem, "Pay rent.", type="commitment", due_at="2026-11-01")
    undated = add(mem, "Learn to sail someday.", type="commitment")
    res = recall(mem, TopicEmbedder(), "python question")
    up = [r.memory.id for r in res.items if r.why == "upcoming"]
    assert up == [overdue.id, tomorrow.id, soon.id][:UPCOMING_MAX]
    assert late.id not in up and undated.id not in up


def test_ranked_by_similarity_and_unrelated_left_out(mem):
    lake = add(mem, "Lives in Lakeview.", type="profile", source="inferred")
    add(mem, "His cat is called Biscuit.")
    res = recall(mem, TopicEmbedder(), "good way to get to know my neighbourhood?")
    assert [(r.memory.id, r.why) for r in res.items] == [(lake.id, "similar")]
    assert res.embedding_error is None


def test_named_entity_pulled_in_without_similarity(mem):
    ava = add(mem, "His sister lives in Denver.", type="person", entities=["Ava"])
    add(mem, "His cat is called Biscuit.")
    res = recall(mem, TopicEmbedder(), "should I take Ava to the gym with me?")
    assert [(r.memory.id, r.why) for r in res.items] == [(ava.id, "entity")]


def test_sensitive_never_recalled_never_embedded(mem):
    add(mem, "His roommate is a nursing student.", type="person", entities=["roommate"])
    add(mem, "His roommate has panic attacks.", type="person", entities=["roommate"], sensitive=True)
    emb = TopicEmbedder()
    res = recall(mem, emb, "my roommate seemed off tonight")
    assert [m.content for m in res.memories] == ["His roommate is a nursing student."]
    sent = "\n".join(t for call in emb.calls for t in call)
    assert "panic" not in sent
    secret = mem.active(include_sensitive=True)[0]
    with pytest.raises(Exception, match="never embedded"):
        mem.set_embeddings("fake-embed-1", [(secret.id, [1.0] * 7)])


def test_embedding_failure_falls_back_to_recency_and_does_not_raise(mem):
    old = add(mem, "Old episode.")
    new = add(mem, "New episode.")
    res = recall(mem, TopicEmbedder(fail=True), "anything")
    assert "rate-limiting" in res.embedding_error
    assert [r.memory.id for r in res.items] == [new.id, old.id]
    assert all(r.why == "recent" for r in res.items)


def test_no_embedder_still_recalls(mem):
    veg = add(mem, "Is vegetarian.", type="preference", restriction=True)
    res = recall(mem, None, "dinner?")
    assert res.items[0].memory.id == veg.id and res.embedding_error


def test_vectors_only_embedded_once(mem):
    add(mem, "Lives in Lakeview.")
    emb = TopicEmbedder()
    r = Recaller(mem, emb)
    asyncio.run(r.recall("area?", NOW))
    asyncio.run(r.recall("area again?", NOW))
    assert sum(len(c) for c in emb.calls) == 3  # one memory once, plus two queries


def test_model_change_reembeds_and_never_mixes_models(mem):
    lake = add(mem, "Lives in Lakeview.")
    asyncio.run(Recaller(mem, TopicEmbedder("fake-embed-1")).sync())
    assert mem.needs_embedding("fake-embed-1") == []
    assert [m.id for m in mem.needs_embedding("fake-embed-2")] == [lake.id]
    # before syncing, a search with the new model sees no old-model vectors
    assert mem.nearest([0, 0, 1, 0, 0, 0, 0.05], "fake-embed-2", 5) == []
    emb2 = TopicEmbedder("fake-embed-2")
    res = recall(mem, emb2, "neighbourhood?")  # sync happens inside recall
    assert emb2.calls[0] == ["Lives in Lakeview."]
    assert [r.memory.id for r in res.items] == [lake.id]
    assert mem.needs_embedding("fake-embed-2") == []


def test_superseded_and_deleted_memories_not_recalled(mem):
    old = add(mem, "Lives in Riverton, near the area's train station.")
    asyncio.run(Recaller(mem, TopicEmbedder()).sync())
    new = mem.update(old.id, "Lives in Lakeview.", source="stated", actor="test")
    gone = add(mem, "Thinking about a new neighbourhood gym.")
    mem.delete(gone.id, actor="test")
    res = recall(mem, TopicEmbedder(), "neighbourhood?")
    assert [r.memory.id for r in res.items] == [new.id]


def test_similar_capped_and_lukewarm_matches_dropped(mem):
    for i in range(10):
        add(mem, f"Went to the gym, visit {i}.")  # strong: one gym word
    res = recall(mem, TopicEmbedder(), "gym tomorrow?")
    assert len([r for r in res.items if r.why == "similar"]) == SIMILAR_MAX


def test_match_below_80_percent_of_best_dropped_even_above_the_floor(mem):
    strong = add(mem, "Went to the gym.")
    weak = add(mem, "Went to the gym after dinner.")  # cosine ~0.71 to the query: above 0.45, below 0.8 x best
    res = recall(mem, TopicEmbedder(), "gym tomorrow?")
    assert [r.memory.id for r in res.items if r.why == "similar"] == [strong.id]
    assert weak.id not in [r.memory.id for r in res.items]


def test_similarity_weighted_by_confidence(mem):
    guess = add(mem, "Seems to like the gym.", type="observation", source="inferred", confidence=0.5)
    fact = add(mem, "Goes to the gym.")
    res = recall(mem, TopicEmbedder(), "gym?")
    similar = [r.memory.id for r in res.items if r.why == "similar"]
    assert similar == [fact.id]  # 0.5 x the same similarity is under 80% of the fact's score


def test_lone_guess_still_recalled_when_it_is_the_best_match(mem):
    guess = add(mem, "Seems to do his best gym sessions late.", type="observation", source="inferred",
                confidence=0.5)
    add(mem, "His cat is called Biscuit.")
    res = recall(mem, TopicEmbedder(), "gym?")
    assert [(r.memory.id, r.why) for r in res.items] == [(guess.id, "similar")]


def test_extractor_sees_similar_and_newest_never_sensitive(mem):
    lake = add(mem, "Lives in Lakeview.")
    for i in range(12):
        add(mem, f"Went to the gym, visit {i}.")
    add(mem, "Lives near a quiet area.", sensitive=True)
    shown = asyncio.run(Recaller(mem, TopicEmbedder()).for_extractor("moved out of my neighbourhood"))
    assert shown[0].id == lake.id
    assert not any(m.sensitive for m in shown)
    assert asyncio.run(Recaller(mem, TopicEmbedder(fail=True)).for_extractor("x")) is None
