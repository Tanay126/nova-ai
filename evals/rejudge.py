"""Re-judge saved replies without regenerating them, to measure judge noise.

    uv run python -m evals.rejudge <results file> [<results file> ...] --times 5 --judge gpt-oss-120b [--seed 7]

Each graded reply in each results file is judged `--times` times with the case's current rubric, temperature 0, and
a fixed seed if the gateway accepts one (checked with one call first; if it is refused the run continues without a
seed and says so). Writes a results file (every verdict and reason) and one SUMMARY.md row per input file:
runs = replies x times, passes = passing verdicts, classes = how many replies got the same verdict every time.
"""
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import yaml

from app.llm import LLMError, build_llm
from evals.record import RESULTS, record_run
from evals.run import CASES, judge


def _judge_llm(model: str | None, seed: int | None):
    options = {"temperature": 0} | ({"seed": seed} if seed is not None else {})
    return build_llm(model, background=True, fallback=False, options=options, format="json")


async def main(files: list[str], times: int, judge_model: str | None, seed: int | None) -> int:
    cases = {c["name"]: c for c in (yaml.safe_load(p.read_text()) for p in sorted(CASES.glob("*.yaml")))}
    settings = {"temperature": 0, "seed": seed, "seed_accepted": None}
    llm = _judge_llm(judge_model, seed)
    if seed is not None:  # does the gateway accept a seed? one harmless call
        try:
            await llm.chat([{"role": "user", "content": 'Answer only with JSON: {"ok": true}'}])
            settings["seed_accepted"] = True
        except LLMError as e:
            settings["seed_accepted"], settings["seed_error"] = False, str(e)[:200]
            llm = _judge_llm(judge_model, None)
    settings["judge"] = getattr(llm, "model", "?")
    print(f"judge {settings['judge']}, temperature 0, seed {seed} "
          f"({'accepted' if settings['seed_accepted'] else 'not sent' if seed is None else 'refused, not used'})")

    for f in files:
        src = json.loads((Path(f) if Path(f).exists() else RESULTS / f).read_text())
        rows = []
        for i, run in enumerate(src["runs"], 1):
            case = cases[run["name"]]
            transcript = [tuple(t) for t in run["transcript"]][:-1]  # up to his message, as when first judged
            original = run.get("judge", {}).get("pass", run["passed"])
            verdicts = []
            for _ in range(times):
                ok, reason = await judge(llm, case, transcript, run["graded_reply"])
                verdicts.append({"pass": ok, "reason": reason})
            n_pass = sum(v["pass"] for v in verdicts)
            rows.append({"name": run["name"], "reply_index": i, "graded_reply": run["graded_reply"],
                         "original_pass": original, "passes": n_pass, "times": times,
                         "unanimous": n_pass in (0, times), "verdicts": verdicts})
            print(f"  {Path(f).name} #{i:<2} original {'ok ' if original else 'bad'} -> {n_pass}/{times} pass "
                  f"{'(unanimous)' if n_pass in (0, times) else '(SPLIT)'}")
        unanimous = sum(r["unanimous"] for r in rows)
        payload = {"suite": "rejudge", "source": Path(f).name, "settings": settings,
                   "at": datetime.now().isoformat(timespec="seconds"), "repeat": times * len(rows), "errors": {},
                   "runs": [{"name": r["name"], "passed": v["pass"]} for r in rows for v in r["verdicts"]],
                   "replies": rows}
        path = record_run(f"rejudge_{Path(f).stem}", "rejudge", payload, f"judge x{times}, T=0, seed={seed}"
                          f"{'' if settings['seed_accepted'] or seed is None else ' (refused)'}")
        from evals.record import set_classes
        set_classes(path.name, rows[0]["name"], f"{unanimous}/{len(rows)} replies unanimous; source {Path(f).name}")
        print(f"  -> {unanimous}/{len(rows)} replies got the same verdict all {times} times; {path}")
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    flags = {"--times": "5", "--judge": None, "--seed": None}
    for flag in flags:
        if flag in args:
            i = args.index(flag)
            flags[flag] = args[i + 1]
            del args[i:i + 2]
    sys.exit(asyncio.run(main(args, int(flags["--times"]), flags["--judge"],
                              int(flags["--seed"]) if flags["--seed"] is not None else None)))
