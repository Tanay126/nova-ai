"""NOVA's memory evals. Synthetic data only: no real personal details, ever.

    uv run python -m evals.run --suite memory --repeat 5 --model qwen35-27b --judge gpt-oss-120b

Each case gets one shared MemoryStore (seeded from `setup`) and a fresh conversation per session,
so the only way a fact crosses sessions is through memory. A case passes when every turn's rule
checks and judge pass, the final memory state matches `memory_checks`, and the request bodies
NOVA actually sent match `payload_checks`.

Every NOVA request (chat now; extraction and embeddings once steps 3-4 exist) must go through the
recording transport, so `payload_checks` see everything that left the machine. The judge's requests
are eval plumbing and aren't recorded.
"""
import json
import re
from datetime import datetime
from pathlib import Path

import httpx
import yaml
from cryptography.fernet import Fernet

from app.agent import handle_turn
from app.llm import LLMError, build_llm
from app.store import Store
from channels.base import IncomingMessage
from evals.checks import check_reply
from evals.run import EVALS, RESULTS, _tmp, judge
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


def payload_fails(bodies: list[str], checks: dict) -> list[str]:
    sent = "\n".join(bodies).lower()
    fails = [f"payload: {s!r} was sent to the gateway" for s in checks.get("must_not_contain", [])
             if s.lower() in sent]
    fails += [f"payload: {s!r} never reached the gateway (recall missing?)" for s in checks.get("must_contain", [])
              if s.lower() not in sent]
    return fails


async def run_case(case: dict, model: str | None, judge_llm) -> dict:
    rec = RecordingTransport()
    llm = build_llm(model, fallback=False, transport=rec)
    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    seed(mem, case.get("setup", []))
    fails, transcript, latencies = [], [], []
    try:
        for s, session in enumerate(case["sessions"], 1):
            store = Store(":memory:")  # a fresh conversation: only memory carries over
            convo = []
            for t, turn in enumerate(session, 1):
                turn = {"say": turn} if isinstance(turn, str) else turn
                msg = IncomingMessage(channel="eval", text=turn["say"], received_at=datetime.now())
                result = await handle_turn(msg, llm, store, memories=mem)
                if task := getattr(result, "memory_task", None):  # learning runs after the reply (step 3)
                    await task
                latencies.append(result.latency_ms)
                convo.append(("user", turn["say"]))
                where = f"s{s}t{t}"
                fails += [f"{where}: {f}" for f in check_reply(result.reply, turn.get("checks", {}))]
                if "judge" in turn:
                    ok, reason = await judge(judge_llm, turn, convo, result.reply)
                    if not ok:
                        fails.append(f"{where} judge: {reason}")
                convo.append(("assistant", result.reply))
                transcript.append((where, turn["say"], result.reply))
        fails += memory_fails(mem, case.get("memory_checks", {}))
        fails += payload_fails(rec.bodies, case.get("payload_checks", {}))
    finally:
        await rec.close_for_real()
        mem.close()
    return {"name": case["name"], "passed": not fails, "fails": fails, "transcript": transcript,
            "latencies_ms": latencies, "requests_sent": len(rec.bodies)}


async def main(names: list[str], repeat: int, model: str | None, judge_model: str | None) -> int:
    (_tmp / "profile.md").write_text((EVALS / "memory_profile.md").read_text())  # synthetic persona
    judge_llm = build_llm(judge_model, background=True, fallback=False, options={"temperature": 0}, format="json")
    model_name = model or getattr(build_llm(fallback=False), "model", "?")
    cases = [yaml.safe_load(p.read_text()) for p in sorted(CASES.glob("*.yaml"))]
    if names:
        cases = [c for c in cases if c["name"] in names]

    results, case_passed = [], {}
    for case in cases:
        runs = []
        for _ in range(repeat):
            try:
                runs.append(await run_case(case, model, judge_llm))
            except LLMError as e:
                print(f"ERROR  {case['name']}: {e}")
                return 2
        wins = sum(r["passed"] for r in runs)
        case_passed[case["name"]] = wins * 2 > repeat
        results += runs
        print(f"{'PASS' if case_passed[case['name']] else 'FAIL'}  {case['name']:<18} {wins}/{repeat}")
        for r in runs:
            print(f"        {'ok ' if r['passed'] else 'bad'} {r['transcript'][-1][2]!r}")
            for f in r["fails"]:
                print(f"            - {f}")

    passed = sum(case_passed.values())
    lat = [ms for r in results for ms in r["latencies_ms"]]
    avg_ms = round(sum(lat) / len(lat)) if lat else 0
    print(f"\n{passed}/{len(case_passed)} memory evals passed ({model_name}, {repeat} run(s) each, "
          f"judge {getattr(judge_llm, 'model', '?')}, avg {avg_ms} ms/turn)")
    RESULTS.mkdir(exist_ok=True)
    Path(RESULTS / f"memory_{model_name.replace(':', '_')}.json").write_text(json.dumps(
        {"suite": "memory", "model": model_name, "judge": getattr(judge_llm, "model", "?"),
         "at": datetime.now().isoformat(timespec="seconds"), "repeat": repeat, "avg_latency_ms": avg_ms,
         "passed": case_passed, "runs": results}, indent=2))
    return 0 if passed == len(case_passed) else 1
