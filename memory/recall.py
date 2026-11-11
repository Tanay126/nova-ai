"""Recall: which memories go into this turn's prompt. At most RECALL_LIMIT, in this order:

1. The core, every turn: what he stated about himself and his preferences (profile and preference
   memories with source "stated"), restrictions first, at most CORE_MAX. A restriction must hold on
   "plan a dinner party" even though that message never mentions it, and similarity alone misses that.
   (data/profile.md is separate: it always goes in the prompt and doesn't count here.)
2. Open commitments due within DUE_SOON_DAYS (overdue ones too), soonest first, at most UPCOMING_MAX.
3. Memories about a person or project the message names.
4. Memories similar to the message, at most SIMILAR_MAX. Each scores cosine similarity times the
   memory's confidence, so a guess ranks below a fact. A memory needs a raw similarity of at least
   MIN_SIMILARITY and a score of at least RELATIVE_CUTOFF of the best match's, so a pile of
   lukewarm matches can't ride in behind one good one.

Sensitive memories never come out of here: they're held back from chat until routing is decided,
and they're never embedded. Vectors carry their model's ID and are only compared with vectors from
the same model; sync() embeds anything new and re-embeds everything when the model changes.

If embedding fails (or there's no embedding model), 3-4 fall back to entity matches, then the newest
memories, and the turn goes on. Nothing here raises.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from app.llm import Embedder, LLMError
from memory.store import Memory, MemoryStore, MemoryStoreError

RECALL_LIMIT = 12
CORE_MAX = 5
CORE_TYPES = ("profile", "preference")
UPCOMING_MAX = 3
DUE_SOON_DAYS = 3
SIMILAR_MAX = 6
SEMANTIC_K = 20
# Calibrated 2026-10-29 on 9 synthetic memories with qwen3-embedding-8b, no query instruction: relevant
# matches scored 0.46-0.63, an unrelated Python question topped out at 0.38. Recheck once real data grows.
MIN_SIMILARITY = 0.45
RELATIVE_CUTOFF = 0.8
ENTITY_BONUS = 0.2
RECENCY_BOOST = 0.05  # at most, for a memory made today; halves every RECENCY_HALF_LIFE_DAYS
RECENCY_HALF_LIFE_DAYS = 14
EMBED_BATCH = 32
EXTRACTOR_SIMILAR = 30  # the extractor sees these most-similar memories plus the newest EXTRACTOR_NEWEST
EXTRACTOR_NEWEST = 10


@dataclass
class Recalled:
    memory: Memory
    why: str  # "core" | "upcoming" | "entity" | "similar" | "recent"
    score: float = 0.0


@dataclass
class RecallResult:
    items: list[Recalled] = field(default_factory=list)
    embedding_error: str | None = None  # set when ranking fell back; safe to log, never memory text

    @property
    def memories(self) -> list[Memory]:
        return [r.memory for r in self.items]


def _recency(m: Memory, now: datetime) -> float:
    age_days = max((now - datetime.fromisoformat(m.created_at)).total_seconds() / 86400, 0)
    return RECENCY_BOOST * 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)


def _names_entity(m: Memory, text: str) -> bool:
    return any(re.search(rf"\b{re.escape(e)}\b", text, re.I) for e in m.entities)


class Recaller:
    def __init__(self, store: MemoryStore, embedder: Embedder | None):
        self.store = store
        self.embedder = embedder
        self._last_query: tuple[str, str, list[float]] | None = None  # (model, text, vector): reply then learning

    async def sync(self) -> int:
        """Embed every active non-sensitive memory that has no vector from the current model. Returns how many."""
        if not self.embedder:
            return 0
        model = self.embedder.model
        stale = self.store.needs_embedding(model)
        for i in range(0, len(stale), EMBED_BATCH):
            batch = stale[i:i + EMBED_BATCH]
            vectors = await self.embedder.embed([m.content for m in batch])
            self.store.set_embeddings(model, [(m.id, v) for m, v in zip(batch, vectors)])
        return len(stale)

    async def _similar(self, text: str, k: int) -> list[tuple[Memory, float]]:
        """(memory, raw cosine similarity), best first. Raises LLMError or MemoryStoreError."""
        await self.sync()
        model = self.embedder.model
        if self._last_query and self._last_query[:2] == (model, text):
            qv = self._last_query[2]
        else:
            (qv,) = await self.embedder.embed([text])
            self._last_query = (model, text, qv)
        return self.store.nearest(qv, model, k)

    async def recall(self, text: str, now: datetime, embed: bool = True) -> RecallResult:
        """Memories for a turn whose message is `text`. `now` is his local time (timezone-aware). `embed=False`
        (a lane-B follow-up turn, plan section 8 rule c) makes no embedding call and uses the no-embedding
        fallback."""
        res = RecallResult()
        taken: set[str] = set()

        def take(m: Memory, why: str, score: float = 0.0) -> None:
            if m.id not in taken and len(res.items) < RECALL_LIMIT:
                taken.add(m.id)
                res.items.append(Recalled(m, why, score))

        pool = self.store.active(include_sensitive=False)  # newest first; never sensitive
        core = [m for m in pool if m.source == "stated" and m.type in CORE_TYPES]
        for m in sorted(core, key=lambda m: not m.restriction)[:CORE_MAX]:  # stable: newest first within
            take(m, "core")
        until = (now + timedelta(days=DUE_SOON_DAYS)).strftime("%Y-%m-%dT%H:%M")
        for m in self.store.upcoming(until)[:UPCOMING_MAX]:
            take(m, "upcoming")

        similar: list[tuple[Memory, float]] = []
        if not embed:
            res.embedding_error = "skipped: lane-B follow-up turn"
        elif self.embedder:
            try:
                similar = await self._similar(text, SEMANTIC_K)
            except (LLMError, MemoryStoreError, ValueError) as e:
                res.embedding_error = str(e)
        else:
            res.embedding_error = "no embedding model configured"

        utc_now = now.astimezone(timezone.utc)
        for m in sorted((m for m in pool if _names_entity(m, text)), key=lambda m: _recency(m, utc_now),
                        reverse=True):
            take(m, "entity", ENTITY_BONUS)

        if res.embedding_error is None:
            scored = [(m, sim * m.confidence) for m, sim in similar if sim >= MIN_SIMILARITY]
            best = max((s for _, s in scored), default=0.0)
            ranked = sorted(((s + _recency(m, utc_now), m) for m, s in scored if s >= RELATIVE_CUTOFF * best),
                            key=lambda r: r[0], reverse=True)
            for score, m in [(s, m) for s, m in ranked if m.id not in taken][:SIMILAR_MAX]:
                take(m, "similar", score)
        else:
            for m in pool:  # newest first
                take(m, "recent")
        return res

    async def for_extractor(self, text: str) -> list[Memory] | None:
        """What the extractor sees: the memories most similar to his message plus the newest few.

        No similarity floor: the extractor needs anything his message might update or contradict.
        None when embedding fails, so the caller can fall back to newest-only.
        """
        if not self.embedder:
            return None
        try:
            similar = [m for m, _ in await self._similar(text, EXTRACTOR_SIMILAR)]
        except (LLMError, MemoryStoreError, ValueError):
            return None
        seen = {m.id for m in similar}
        newest = [m for m in self.store.active(include_sensitive=False)[:EXTRACTOR_NEWEST] if m.id not in seen]
        return similar + newest
