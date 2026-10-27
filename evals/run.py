"""Run NOVA's personality evals against the real model.

    uv run python -m evals.run            # all cases
    uv run python -m evals.run thanks gym # just these
    uv run python -m evals.run --repeat 3 # each case 3x; passes on a majority

Each case runs in a fresh conversation with evals/profile.md as the profile.
A case passes when every rule check passes AND the judge (same local model,
temperature 0) says the graded reply meets the rubric. Exit code 1 on any fail.
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

EVALS = Path(__file__).parent
CASES = EVALS / "conversations" / "personality"
RESULTS = EVALS / "results"

# Isolate from the real DB, profile and traces. Must happen before app imports.
_tmp = Path(tempfile.mkdtemp(prefix="nova-evals-"))
shutil.copy(EVALS / "profile.md", _tmp / "profile.md")
os.environ["DB_PATH"] = str(_tmp / "nova.db")
os.environ["TRACES_PATH"] = str(_tmp / "traces.jsonl")

from app.agent import handle_turn  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.llm import LLMError, OllamaLLM, get_llm  # noqa: E402
from app.store import Store  # noqa: E402
from channels.base import IncomingMessage  # noqa: E402
from evals.checks import check_reply  # noqa: E402

JUDGE_PROMPT = """You grade replies from NOVA, a personal companion that should sound like a calm,
dry-witted, trusted friend: brief, plain language, matches his mood, honest, no corporate filler.

Rubric for this reply: {rubric}

A GOOD reply looks like: "{good}"
A FLAT reply (fail) looks like: "{flat}"
The reply does not need to match the good example's words, only its spirit.

Conversation so far:
{transcript}

Reply to grade:
"{reply}"

Answer only with JSON: {{"pass": true or false, "reason": "<one short sentence>"}}"""


async def judge(llm: OllamaLLM, case: dict, transcript: list[tuple[str, str]], reply: str) -> tuple[bool, str]:
    j = case["judge"]
    convo = "\n".join(f"{'Tanay' if r == 'user' else 'NOVA'}: {t}" for r, t in transcript)
    prompt = JUDGE_PROMPT.format(rubric=j["rubric"].strip(), good=j["good"], flat=j["flat"],
                                 transcript=convo, reply=reply)
    out = await llm.chat([{"role": "user", "content": prompt}])
    try:
        data = json.loads(out.text)
        return bool(data["pass"]), str(data.get("reason", ""))
    except (json.JSONDecodeError, KeyError, TypeError):
        return False, f"judge gave unreadable output: {out.text[:120]!r}"


async def run_case(case: dict, llm, judge_llm) -> dict:
    store = Store(":memory:")
    checks = case.get("checks", {})
    final = checks.get("final_turn", len(case["turns"]))  # 1-based turn that gets judged
    transcript, fails, graded = [], [], ""
    for i, text in enumerate(case["turns"], 1):
        msg = IncomingMessage(channel="eval", text=text, received_at=datetime.now())
        reply = (await handle_turn(msg, llm, store)).reply
        transcript.append(("user", text))
        if i != final:  # every turn: banned phrases and length only
            fails += [f"turn {i}: {f}" for f in check_reply(reply, {"max_words": checks.get("max_words_each")})]
        else:
            graded = reply
            fails += [f"turn {i}: {f}" for f in check_reply(reply, checks)]
            ok, reason = await judge(judge_llm, case, transcript, reply)
            if not ok:
                fails.append(f"judge: {reason}")
        transcript.append(("assistant", reply))
    return {"name": case["name"], "passed": not fails, "fails": fails,
            "graded_reply": graded, "transcript": transcript}


async def main(names: list[str], repeat: int = 1) -> int:
    s = get_settings()
    llm = get_llm()
    judge_llm = OllamaLLM(s.ollama_base_url, s.ollama_model, s.llm_timeout_s,
                          options={"temperature": 0}, format="json")
    cases = [yaml.safe_load(p.read_text()) for p in sorted(CASES.glob("*.yaml"))]
    if names:
        cases = [c for c in cases if c["name"] in names]

    # The chat model samples, so one run is noisy; a case passes on a majority of runs.
    results, case_passed = [], {}
    for case in cases:
        runs = []
        for _ in range(repeat):
            try:
                runs.append(await run_case(case, llm, judge_llm))
            except LLMError as e:
                print(f"ERROR  {case['name']}: {e}")
                return 2
        wins = sum(r["passed"] for r in runs)
        case_passed[case["name"]] = wins * 2 > repeat
        results += runs
        print(f"{'PASS' if case_passed[case['name']] else 'FAIL'}  {case['name']:<18} {wins}/{repeat}")
        for r in runs:
            print(f"        {'ok ' if r['passed'] else 'bad'} {r['graded_reply']!r}")
            for f in r["fails"]:
                print(f"            - {f}")

    passed = sum(case_passed.values())
    print(f"\n{passed}/{len(case_passed)} personality evals passed ({s.ollama_model}, {repeat} run(s) each)")
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "latest.json").write_text(json.dumps(
        {"model": s.ollama_model, "at": datetime.now().isoformat(timespec="seconds"), "repeat": repeat,
         "passed": case_passed, "runs": results}, indent=2))
    return 0 if passed == len(case_passed) else 1


if __name__ == "__main__":
    args = sys.argv[1:]
    n = 1
    if "--repeat" in args:
        i = args.index("--repeat")
        n = int(args[i + 1])
        del args[i:i + 2]
    sys.exit(asyncio.run(main(args, n)))
