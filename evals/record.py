"""Eval evidence: every run keeps its own results file, and a tracked one-line-per-case summary.

Results files (evals/results/, gitignored) hold every reply and the judge's reason for each judged turn. They are
never overwritten: each run gets a timestamped name, created exclusively, with a counter if the name is taken.
evals/SUMMARY.md (tracked) gets one row per case per run: date, commit, suite, case, flags, runs, passes, errors,
classes and the results file name. No reply text ever goes in the summary.
"""
import json
import subprocess
from datetime import datetime
from pathlib import Path

EVALS = Path(__file__).parent
RESULTS = EVALS / "results"
SUMMARY = EVALS / "SUMMARY.md"
HEADER = ("# Eval summary\n\nOne row per case per run, appended by `evals/run.py`. Counts only, no reply text; the "
          "replies and judge reasons are in the results file (gitignored, under `evals/results/`).\n\n"
          "| date | commit | suite | case | flags | runs | passes | errors | classes | results file |\n"
          "|---|---|---|---|---|---|---|---|---|---|\n")


def commit(cwd: Path = EVALS) -> str:
    """Short HEAD hash, with -dirty if tracked files other than SUMMARY.md have uncommitted changes; '?' outside
    git. SUMMARY.md is excluded: its own new rows aren't code changes."""
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=cwd, capture_output=True, text=True,
                              check=True).stdout.strip()
        top = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True,
                                  check=True).stdout.strip())
        rel = SUMMARY.resolve().relative_to(top.resolve()) if SUMMARY.resolve().is_relative_to(top.resolve()) \
            else None
        exclude = [f":(exclude){rel.as_posix()}"] if rel else []
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no", "--", ".", *exclude],
                               cwd=top, capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "?"
    return head + ("-dirty" if dirty else "")


def save_results(prefix: str, payload: dict, results_dir: Path = RESULTS, now: datetime | None = None) -> Path:
    """Write payload to a new file; never replaces an existing one."""
    results_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%dT%H%M%S")
    safe = prefix.replace(":", "_").replace("/", "_")
    for n in range(1000):
        path = results_dir / f"{safe}_{stamp}{'' if n == 0 else f'_{n}'}.json"
        try:
            with path.open("x") as f:  # exclusive create: fails if the file exists
                f.write(json.dumps(payload, indent=2))
            return path
        except FileExistsError:
            continue
    raise RuntimeError(f"couldn't find a free results file name for {safe}_{stamp}")


def _cell(v) -> str:
    return str(v).replace("|", "/").replace("\n", " ")


def append_summary(rows: list[dict], summary: Path = SUMMARY) -> None:
    """Append one table row per dict (keys: date, commit, suite, case, flags, runs, passes, errors, classes, file)."""
    if not summary.exists():
        summary.write_text(HEADER)
    cols = ("date", "commit", "suite", "case", "flags", "runs", "passes", "errors", "classes", "file")
    with summary.open("a") as f:
        for r in rows:
            f.write("| " + " | ".join(_cell(r.get(c, "")) for c in cols) + " |\n")


def rows_for(payload: dict, suite: str, results_file: str, commit_id: str, flags: str) -> list[dict]:
    """Summary rows from a results payload ({"repeat", "errors", "runs": [{"name", "passed"}]})."""
    date = str(payload.get("at", ""))[:10] or datetime.now().strftime("%Y-%m-%d")
    names = list(dict.fromkeys([r["name"] for r in payload.get("runs", [])] + list(payload.get("errors", {}))))
    case_flags = payload.get("case_flags") or {}  # flags pinned for one case (evals/flags.py) win
    return [{"date": date, "commit": commit_id, "suite": suite, "case": n, "flags": case_flags.get(n, flags),
             "runs": payload.get("repeat", ""), "passes": sum(r["passed"] for r in payload["runs"] if r["name"] == n),
             "errors": len(payload.get("errors", {}).get(n, [])), "classes": "", "file": results_file}
            for n in names]


def record_run(prefix: str, suite: str, payload: dict, flags: str, commit_id: str | None = None,
               results_dir: Path = RESULTS, summary: Path = SUMMARY) -> Path:
    """Save the results file and append its summary rows. Returns the results file path."""
    path = save_results(prefix, payload, results_dir)
    append_summary(rows_for(payload, suite, path.name, commit_id or commit(), flags), summary)
    return path


def set_classes(results_file: str, case: str, classes: str, summary: Path = SUMMARY) -> bool:
    """Fill the classes cell of the row for this results file and case (after reading the replies)."""
    lines = summary.read_text().splitlines(keepends=True)
    hit = False
    for i, line in enumerate(lines):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 10 and cells[3] == case and cells[9] == results_file:
            cells[8] = _cell(classes)
            lines[i] = "| " + " | ".join(cells) + " |\n"
            hit = True
    if hit:
        summary.write_text("".join(lines))
    return hit


if __name__ == "__main__":
    import sys
    a = sys.argv[1:]
    if len(a) == 4 and a[0] == "classes":
        sys.exit(0 if set_classes(a[1], a[2], a[3]) else 1)
    if len(a) == 5 and a[0] == "import":  # a results file written by an older runner (e.g. in a worktree)
        _, src, suite, commit_id, flags = a
        print(record_run(f"{suite}_{commit_id}", suite, json.loads(Path(src).read_text()), flags, commit_id))
        sys.exit(0)
    sys.exit("usage: python -m evals.record classes <results file name> <case> '<classes>'\n"
             "       python -m evals.record import <results.json> <suite> <commit> <flags>")
