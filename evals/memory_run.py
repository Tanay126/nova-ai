"""NOVA's memory evals. Synthetic data only: no real personal details, ever.

    uv run python -m evals.run --suite memory --repeat 5 --model qwen35-27b --judge gpt-oss-120b

Each case gets one shared MemoryStore (seeded from `setup`) and a fresh conversation per session,
so the only way a fact crosses sessions is through memory. A case passes when every turn's rule
checks and judge pass, the final memory state matches `memory_checks`, and the request bodies
NOVA actually sent match `payload_checks`: `must_not_contain` covers every request (chat, extraction,
embeddings), while `must_contain` is checked on chat requests only, so a control memory can't pass
just because the extractor's prompt lists it.

Every NOVA request (chat, extraction, embeddings) must go through a
recording transport, so `payload_checks` see everything that left the machine. The judge's requests
are eval plumbing and aren't recorded.
"""
import json
import re
from datetime import datetime

import httpx
import yaml
from cryptography.fernet import Fernet

from app.agent import handle_turn
from app.llm import LLMError, build_embedder, build_llm
from app.store import Store
from channels.base import IncomingMessage
from evals.bodyhash import digest, mask_clock
from evals.checks import check_reply
from evals.flags import describe, pinned, preflight
from evals.record import record_run
from evals.run import EVALS, _tmp, judge
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import MemoryStore

CASES = EVALS / "conversations" / "memory"


class RecordingTransport(httpx.AsyncBaseTransport):
    """Passes requests through to the network and keeps every request body, decoded."""

    def __init__(self):
        self._inner = httpx.AsyncHTTPTransport()
        self.bodies: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8", "replace")
        try:  # undo JSON escaping so non-ASCII text can't hide from the checks
            body = json.dumps(json.loads(body), ensure_ascii=False)
        except json.JSONDecodeError:
            pass
        self.bodies.append(body)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        pass  # each AsyncClient closes its transport; keep ours open for the whole case

    async def close_for_real(self) -> None:
        await self._inner.aclose()


def seed(mem: MemoryStore, setup: list[dict]) -> None:
    ids: dict[str, str] = {}
    for m in setup:
        ids[m["key"]] = mem.add(
            m["type"], m["content"], source=m["source"], actor="eval-setup", entities=m.get("entities", []),
            confidence=m.get("confidence"), sensitive=m.get("sensitive", False),
            derived_from=[ids[k] for k in m.get("derived_from", [])]).id


def similar_recalled_fails(recalled: list[tuple[str, str]], chat_body: str, limit: int | None) -> list[str]:
    """Similarity-recalled memories that actually reached the chat request, against a turn's limit."""
    if limit is None:
        return []
    sent = [c for why, c in recalled if why == "similar" and c.lower() in chat_body.lower()]
    return [f"payload: {len(sent)} similarity-recalled memories reached the chat model (max {limit}): {sent}"] \
        if len(sent) > limit else []


def memory_fails(mem: MemoryStore, checks: dict) -> list[str]:
    active = mem.active(include_sensitive=True)
    text = "\n".join(m.content for m in active)
    inferred = "\n".join(m.content for m in active if m.source == "inferred")
    fails = []
    for pat in checks.get("active_must_match", []):
        if not re.search(pat, text, re.I):
            fails.append(f"memory: nothing active matches /{pat}/")
    for pat in checks.get("active_must_not_match", []):
        if m := re.search(pat, text, re.I):
            fails.append(f"memory: still active /{pat}/ ({m.group(0)!r})")
    for pat in checks.get("inferred_must_match", []):
        if not re.search(pat, inferred, re.I):
            fails.append(f"memory: no inferred memory matches /{pat}/ (promoted or lost?)")
    return fails


def payload_fails(bodies: list[str], checks: dict, chat_bodies: list[str] | None = None) -> list[str]:
    sent = "\n".join(bodies).lower()
    chat = "\n".join(bodies if chat_bodies is None else chat_bodies).lower()
    fails = [f"payload: {s!r} was sent to the gateway" for s in checks.get("must_not_contain", [])
             if s.lower() in sent]
    fails += [f"payload: {s!r} never reached the chat model (recall missing?)"
              for s in checks.get("must_contain", []) if s.lower() not in chat]
    return fails


async def run_case(case: dict, model: str | None, judge_llm) -> dict:
    rec, extract_rec = RecordingTransport(), RecordingTransport()
    llm = build_llm(model, fallback=False, transport=rec)
    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    seed(mem, case.get("setup", []))
    # embedding requests go through extract_rec too, so must_not_contain covers them
    keeper = MemoryKeeper(mem, build_llm(background=True, fallback=False, transport=extract_rec,
                                         options={"temperature": 0}, format="json"),
                          Recaller(mem, build_embedder(transport=extract_rec)))
    fails, transcript, latencies, recall_ms, learn_log = [], [], [], [], []
    try:
        for s, session in enumerate(case["sessions"], 1):
            store = Store(":memory:")  # a fresh conversation: only memory carries over
            convo = []
            for t, turn in enumerate(session, 1):
                turn = {"say": turn} if isinstance(turn, str) else turn
                msg = IncomingMessage(channel="eval", text=turn["say"], received_at=datetime.now())
                sent_before = len(rec.bodies)
                result = await handle_turn(msg, llm, store, memory=keeper)
                if result.failed:  # a plain failure reply is a gateway error, not a reply to judge
                    raise result.failed
                # a forget-only turn is answered in code, with no chat request
                chat_body = rec.bodies[-1] if len(rec.bodies) > sent_before else ""
                if result.memory_task:  # learning runs after the reply; wait so the next turn sees it
                    learned = await result.memory_task
                    learn_log.append((f"s{s}t{len(convo) // 2 + 1}", learned.applied, learned.skipped))
                latencies.append(result.latency_ms)
                recall_ms.append(result.recall_ms)
                convo.append(("user", turn["say"]))
                where = f"s{s}t{t}"
                fails += [f"{where}: {f}" for f in check_reply(result.reply, turn.get("checks", {}))]
                fails += [f"{where} {f}" for f in similar_recalled_fails(
                    result.recalled, chat_body, turn.get("payload_checks", {}).get("max_similar_recalled"))]
                verdict = None
                if "judge" in turn:
                    ok, reason = await judge(judge_llm, turn, convo, result.reply)
                    verdict = {"pass": ok, "reason": reason}
                    if not ok:
                        fails.append(f"{where} judge: {reason}")
                convo.append(("assistant", result.reply))
                transcript.append((where, turn["say"], result.reply, result.recalled, verdict))
        fails += memory_fails(mem, case.get("memory_checks", {}))
        fails += payload_fails(rec.bodies + extract_rec.bodies, case.get("payload_checks", {}),
                               chat_bodies=rec.bodies)
        end_state = [(m.type, m.source, m.content) for m in mem.active(include_sensitive=False)]
    finally:
        await rec.close_for_real()
        await extract_rec.close_for_real()
        mem.close()
    return {"name": case["name"], "passed": not fails, "fails": fails, "transcript": transcript,
            "latencies_ms": latencies, "recall_ms": recall_ms, "requests_sent": len(rec.bodies) + len(extract_rec.bodies), "learned": learn_log,
            # every chat request: hash with only the clock timestamp masked, and how many carried a tools field
            "chat_sha256_clock_masked": [digest(mask_clock(b.encode())) for b in rec.bodies],
            "chat_requests_with_tools": sum("tools" in json.loads(b) for b in rec.bodies),
            "memories_at_end": end_state}


async def main(names: list[str], repeat: int, model: str | None, judge_model: str | None) -> int:
    (_tmp / "profile.md").write_text((EVALS / "memory_profile.md").read_text())  # synthetic persona
    judge_llm = build_llm(judge_model, background=True, fallback=False, options={"temperature": 0}, format="json")
    model_name = model or getattr(build_llm(fallback=False), "model", "?")
    extractor = getattr(build_llm(background=True, fallback=False), "model", "?")
    print(f"chat {model_name}, extractor {extractor}")
    cases = [yaml.safe_load(p.read_text()) for p in sorted(CASES.glob("*.yaml"))]
    if names:
        cases = [c for c in cases if c["name"] in names]

    preflight(cases)  # refuses the whole run, loudly, if a required flag conflicts with what it inherited
    results, case_passed, case_errors, case_flags = [], {}, {}, {}
    for case in cases:
        with pinned(case.get("requires_flags")):  # this case's flags, in this process only
            runs, errors = [], []
            for _ in range(repeat):
                for attempt in (1, 2):  # a slow gateway shouldn't sink the whole suite: retry a run once
                    try:
                        runs.append(await run_case(case, model, judge_llm))
                        break
                    except LLMError as e:
                        if attempt == 2:
                            errors.append(str(e))
            case_flags[case["name"]] = describe(model=model_name, extractor=extractor,
                                                judge=getattr(judge_llm, "model", "?"), judge_temperature=0,
                                                judge_format="json")
        wins = sum(r["passed"] for r in runs)
        case_passed[case["name"]] = wins * 2 > repeat  # an errored run counts as not passed
        if errors:
            case_errors[case["name"]] = errors
        results += runs
        err = f", {len(errors)} gateway error(s)" if errors else ""
        print(f"{'PASS' if case_passed[case['name']] else 'FAIL'}  {case['name']:<18} {wins}/{repeat}{err}")
        for r in runs:
            print(f"        {'ok ' if r['passed'] else 'bad'} {r['transcript'][-1][2]!r}")
            for f in r["fails"]:
                print(f"            - {f}")
        for e in errors:
            print(f"        err {e}")

    passed = sum(case_passed.values())
    lat = [ms for r in results for ms in r["latencies_ms"]]
    avg_ms = round(sum(lat) / len(lat)) if lat else 0
    rec_ms = [ms for r in results for ms in r["recall_ms"]]
    avg_recall = round(sum(rec_ms) / len(rec_ms)) if rec_ms else 0
    print(f"\n{passed}/{len(case_passed)} memory evals passed ({model_name}, {repeat} run(s) each, "
          f"judge {getattr(judge_llm, 'model', '?')}, avg {avg_ms} ms/turn reply + {avg_recall} ms recall)")
    flags = describe(model=model_name, extractor=extractor, judge=getattr(judge_llm, "model", "?"),
                     judge_temperature=0, judge_format="json")
    path = record_run(f"memory_{model_name}__x_{extractor}", "memory",
                      {"suite": "memory", "model": model_name, "extractor": extractor,
                       "judge": getattr(judge_llm, "model", "?"), "flags": flags,
                       "at": datetime.now().isoformat(timespec="seconds"), "repeat": repeat, "avg_latency_ms": avg_ms,
                       "avg_recall_ms": avg_recall, "passed": case_passed, "errors": case_errors,
                       "case_flags": case_flags, "runs": results}, flags)
    print(f"results: {path}")
    return 0 if passed == len(case_passed) else 1
