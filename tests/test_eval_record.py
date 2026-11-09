"""Eval evidence is never overwritten, and the tracked summary holds counts only."""
import json
from datetime import datetime

from evals.record import record_run, save_results, set_classes

SECRETLY_LONG_REPLY = "Nope, not a person. synthetic-reply-marker-7731"


def payload(passes: list[bool]) -> dict:
    return {"at": "2026-11-09T10:00:00", "repeat": len(passes), "errors": {"not_human": ["gateway timeout"]},
            "runs": [{"name": "not_human", "passed": p, "graded_reply": SECRETLY_LONG_REPLY,
                      "judge": {"pass": p, "reason": "synthetic reason"}} for p in passes]}


def test_two_runs_in_the_same_second_keep_both_files(tmp_path):
    now = datetime(2026, 11, 9, 10, 0, 0)
    a = save_results("personality_qwen35-27b", {"run": 1}, tmp_path, now=now)
    b = save_results("personality_qwen35-27b", {"run": 2}, tmp_path, now=now)
    assert a != b
    assert json.loads(a.read_text()) == {"run": 1}
    assert json.loads(b.read_text()) == {"run": 2}


def test_two_recorded_runs_append_rows_and_keep_results(tmp_path):
    summary, results = tmp_path / "SUMMARY.md", tmp_path / "results"
    first = record_run("personality_m", "personality", payload([True, False]), "NOVA_TOOLS=0", "abc1234",
                       results, summary)
    second = record_run("personality_m", "personality", payload([True, True]), "NOVA_TOOLS=1", "abc1234",
                        results, summary)
    assert first != second and first.exists() and second.exists()
    assert len(list(results.iterdir())) == 2
    rows = [line for line in summary.read_text().splitlines() if line.startswith("| 2026-")]
    assert rows == [
        f"| 2026-11-09 | abc1234 | personality | not_human | NOVA_TOOLS=0 | 2 | 1 | 1 |  | {first.name} |",
        f"| 2026-11-09 | abc1234 | personality | not_human | NOVA_TOOLS=1 | 2 | 2 | 1 |  | {second.name} |",
    ]
    # the results file keeps every reply and judge reason; the tracked summary never holds reply text
    saved = json.loads(first.read_text())
    assert saved["runs"][1]["judge"]["reason"] == "synthetic reason"
    assert SECRETLY_LONG_REPLY not in summary.read_text()


def test_classes_fill_only_the_matching_row(tmp_path):
    summary, results = tmp_path / "SUMMARY.md", tmp_path / "results"
    first = record_run("p", "personality", payload([False]), "NOVA_TOOLS=0", "abc1234", results, summary)
    second = record_run("p", "personality", payload([False]), "NOVA_TOOLS=0", "abc1234", results, summary)
    assert set_classes(first.name, "not_human", "1 (b)", summary)
    text = summary.read_text()
    assert f"| 1 (b) | {first.name} |" in text
    assert f"|  | {second.name} |" in text
    assert not set_classes("missing.json", "not_human", "x", summary)


def _import_runner():
    """evals.run points DB_PATH/TRACES_PATH at a temp dir on import; keep that out of other tests."""
    import os
    saved = dict(os.environ)
    try:
        import evals.run as runner
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return runner


def test_personality_runner_writes_a_new_file_and_row_each_run(tmp_path, monkeypatch):
    import asyncio
    from functools import partial

    from evals import record
    runner = _import_runner()

    class FakeLLM:
        model = "fake-model"

    async def fake_case(case, llm, judge_llm):
        return {"name": case["name"], "passed": True, "fails": [], "graded_reply": "Nope.",
                "judge": {"pass": True, "reason": "brief"}, "transcript": [], "latencies_ms": [5]}

    monkeypatch.setattr(runner, "build_llm", lambda *a, **k: FakeLLM())
    monkeypatch.setattr(runner, "run_case", fake_case)
    monkeypatch.setattr(runner, "record_run", partial(record.record_run, commit_id="abc1234",
                                                      results_dir=tmp_path / "results",
                                                      summary=tmp_path / "SUMMARY.md"))
    asyncio.run(runner.main(["not_human"], repeat=2))
    asyncio.run(runner.main(["not_human"], repeat=2))
    files = sorted((tmp_path / "results").iterdir())
    assert len(files) == 2
    assert json.loads(files[0].read_text())["runs"][0]["judge"]["reason"] == "brief"
    rows = [r for r in (tmp_path / "SUMMARY.md").read_text().splitlines() if "| not_human |" in r]
    assert len(rows) == 2 and all("| NOVA_TOOLS=0 | 2 | 2 | 0 |" in r for r in rows)
