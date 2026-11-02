"""Learning from each turn: the background model proposes memory changes; this code enforces the rules.

The model only proposes. Before anything is written, code checks:
- restrictions are stored in his exact words: the quote must appear in his message and in the memory,
  so a label is never expanded into an assumed list or shrunk;
- an inferred "preference" becomes an observation (one passing mention of a taste isn't a preference),
  and inferred confidence is capped (MemoryStore does that);
- sensitive memories are kept only if he asked, and existing ones are never shown to the extractor,
  because its prompt goes to the gateway;
- refs point at memories that exist.

Turns can overlap (a new message while the last turn is still learning). learn() runs one at a time
behind a lock, so each extraction sees everything learned before it, and apply() never awaits, so a
reader can't see a half-applied batch.
"""
import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.context import format_now
from app.llm import LLM, LLMError
from memory.recall import Recaller
from memory.store import TYPES, MemoryStore, MemoryStoreError

PROMPT_PATH = Path(__file__).parent.parent / "app" / "prompts" / "extract.md"
MAX_CONTEXT_MEMORIES = 60  # newest non-sensitive memories shown when there's no recall (or embedding fails)


@dataclass
class LearnResult:
    applied: list[str] = field(default_factory=list)  # "add <id>", "forget <id>,<id>", ...
    skipped: list[str] = field(default_factory=list)  # why an op was refused; never memory text
    sensitive_added: bool = False  # a sensitive memory was stored: hide its turn from later prompts
    removed: list[str] = field(default_factory=list)  # ids forgotten or deleted: hide their source turns too
    model: str = ""  # the extractor model that answered (after any fallback); metadata only
    addons: str = ""  # add-ons the gateway reported acting on the extractor call; metadata only


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("’", "'")).strip().lower()


def _due(mtype: str, due) -> str | None:
    """A commitment's due date if the extractor gave a valid one. A bad date drops the date, not the memory."""
    if mtype != "commitment" or not isinstance(due, str) or not due.strip():
        return None
    try:
        datetime.fromisoformat(due.strip())
    except ValueError:
        return None
    return due.strip()


class MemoryKeeper:
    def __init__(self, store: MemoryStore, llm: LLM, recaller: Recaller | None = None):
        self.store = store
        self.llm = llm  # background model, JSON mode, temperature 0
        self.recaller = recaller  # chat recall, and which memories the extractor sees
        self.lock = asyncio.Lock()
        # Learning still running, with the (user, reply) message ids of its turn. A new turn waits briefly for
        # these, then leaves out any turn whose learning hasn't finished (it might be about to be hidden).
        self.inflight: dict[asyncio.Future, tuple[int, int]] = {}

    async def learn(self, user_text: str, reply: str, message_id: int | None = None) -> LearnResult:
        async with self.lock:
            shown = await self.recaller.for_extractor(user_text) if self.recaller else None
            refs, prompt = self._prompt(user_text, reply, shown)
            try:
                out = await self.llm.chat([{"role": "user", "content": prompt}])
            except LLMError as e:
                return LearnResult(skipped=[f"extractor failed: {e}"])
            meta = {"model": getattr(out, "model", ""), "addons": getattr(out, "addons", "")}
            try:
                ops = json.loads(out.text)["ops"]
                if not isinstance(ops, list):
                    raise TypeError
            except (json.JSONDecodeError, KeyError, TypeError):
                return LearnResult(skipped=["extractor gave unreadable output"], **meta)
            res = self.apply(ops, refs, user_text, message_id)
            res.model, res.addons = meta["model"], meta["addons"]
            return res

    def _prompt(self, user_text: str, reply: str, shown: list | None = None) -> tuple[dict[str, str], str]:
        if shown is None:
            shown = self.store.active(include_sensitive=False)[:MAX_CONTEXT_MEMORIES]
        refs = {f"m{i}": m.id for i, m in enumerate(shown, 1)}
        lines = "\n".join(f"m{i}: [{m.type}, {m.source}] {m.content}" for i, m in enumerate(shown, 1)) or "(none)"
        now = datetime.now(ZoneInfo(get_settings().timezone))
        prompt = (PROMPT_PATH.read_text().replace("{memories}", lines).replace("{now}", format_now(now))
                  .replace("{user}", user_text).replace("{reply}", reply))
        return refs, prompt

    def apply(self, ops: list, refs: dict[str, str], user_text: str, message_id: int | None) -> LearnResult:
        """Validate and write. Synchronous on purpose: no other coroutine runs until the batch is done."""
        res = LearnResult()
        new_refs: dict[str, str] = {}
        for i, op in enumerate(ops):
            if not isinstance(op, dict):
                res.skipped.append(f"op {i}: not an object")
                continue
            try:
                done = self._apply_one(op, refs, new_refs, user_text, message_id)
            except MemoryStoreError as e:
                done = f"skip: {e}"
            if done.startswith("skip: "):
                res.skipped.append(f"op {i} ({op.get('op')}): {done[6:]}")
            else:
                res.applied.append(done)
                if op.get("op") == "add":
                    new_refs[f"n{i}"] = done.split()[1]
                    res.sensitive_added |= self.store.get(done.split()[1]).sensitive
                elif done.startswith(("forget ", "delete ")):
                    res.removed += done.split(" ", 1)[1].split(",")
        return res

    def _apply_one(self, op: dict, refs: dict, new_refs: dict, user_text: str, message_id: int | None) -> str:
        kind = op.get("op")
        if kind in ("forget", "delete", "update"):
            target = refs.get(str(op.get("target")))
            if not target:
                return f"skip: unknown target {op.get('target')!r}"
            if self.store.get(target).status != "active":
                return "skip: target is no longer active"
            if kind == "forget":
                return "forget " + ",".join(self.store.forget(target, message_id=message_id))
            if kind == "delete":
                self.store.delete(target, actor="extractor", message_id=message_id)
                return f"delete {target}"

        if kind not in ("add", "update"):
            return f"skip: unknown op {kind!r}"
        content = str(op.get("content") or "").strip()
        source = op.get("source") if op.get("source") in ("stated", "inferred") else "stated"
        if op.get("restriction"):
            content, why = self._restriction(content, str(op.get("quote") or ""), user_text)
            if why:
                return f"skip: {why}"
        entities = [str(e) for e in op.get("entities") or [] if str(e).strip()]
        confidence = op.get("confidence") if isinstance(op.get("confidence"), (int, float)) else None
        restriction = bool(op.get("restriction"))

        if kind == "update":
            old = self.store.get(refs[str(op["target"])])
            new = self.store.update(old.id, content, source=source, actor="extractor",
                                    entities=entities or None, confidence=confidence, message_id=message_id,
                                    restriction=restriction or old.restriction,
                                    due_at=_due(old.type, op.get("due")))
            return f"update {new.id}"

        mtype = op.get("type")
        if mtype not in TYPES:
            return f"skip: unknown type {mtype!r}"
        if mtype == "preference" and source == "inferred":
            mtype = "observation"  # a taste he didn't state as a preference stays tentative
        sensitive = bool(op.get("sensitive"))
        if sensitive and not op.get("asked_to_remember"):
            return "skip: sensitive and he didn't ask to remember it"
        if any(_norm(m.content) == _norm(content) for m in self.store.active(include_sensitive=sensitive)):
            return "skip: already known"
        derived = []
        for r in op.get("derived_from") or []:
            if (mid := refs.get(str(r)) or new_refs.get(str(r))) is None:
                return f"skip: unknown derived_from ref {r!r}"
            derived.append(mid)
        mem = self.store.add(mtype, content, source=source, actor="extractor", entities=entities,
                             confidence=confidence, sensitive=sensitive, message_id=message_id,
                             derived_from=derived, restriction=restriction, due_at=_due(mtype, op.get("due")))
        return f"add {mem.id}"

    @staticmethod
    def _restriction(content: str, quote: str, user_text: str) -> tuple[str, str | None]:
        """Keep a restriction in his exact words: the quote must be his, and the memory must contain it."""
        q = quote.strip().strip('"').strip()
        if not q:
            return content, "restriction without his exact words"
        if _norm(q) not in _norm(user_text):
            return content, "restriction quote isn't his exact words"
        # Widen to his whole sentence, so a quote of "I'm vegetarian" can't drop "...and no eggs".
        for sentence in re.split(r"(?<=[.!?;])\s+|\n+", user_text.strip()):
            if _norm(q) in _norm(sentence):
                q = sentence.strip().rstrip(".!;")
                break
        if _norm(q) not in _norm(content):
            content = f'{content.rstrip(".") or "Restriction"} (his words: "{q}").'
        return content, None
