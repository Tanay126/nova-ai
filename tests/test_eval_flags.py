# Eval cases declare the flags they need; the runner pins them for that case only, in-process, and refuses to run
# when a required flag is missing (can't take effect) or conflicts with what it inherited. Every flag is recorded.
import os
from pathlib import Path

import pytest

from app import config
from evals.flags import FlagError, describe, pinned, preflight
from evals.record import rows_for

ROOT = Path(__file__).parent.parent


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("NOVA_LOCAL_UI", raising=False)
    monkeypatch.setattr(config, "in_container", lambda: False)
    config.get_settings.cache_clear()
    yield
    config.get_settings.cache_clear()


def test_pins_the_flag_for_the_case_only():
    assert not config.local_ui_enabled()
    with pinned({"NOVA_LOCAL_UI": "1"}):
        assert config.local_ui_enabled() and os.environ["NOVA_LOCAL_UI"] == "1"
        assert "NOVA_LOCAL_UI=1" in describe()
    assert "NOVA_LOCAL_UI" not in os.environ and not config.local_ui_enabled()


def test_never_writes_files():
    env = ROOT / ".env"
    before = env.stat().st_mtime_ns if env.exists() else None
    docker = (ROOT / "Dockerfile").read_bytes()
    with pinned({"NOVA_LOCAL_UI": "1"}):
        pass
    assert (env.stat().st_mtime_ns if env.exists() else None) == before
    assert (ROOT / "Dockerfile").read_bytes() == docker


def test_refuses_a_conflicting_inherited_flag(monkeypatch):
    monkeypatch.setenv("NOVA_LOCAL_UI", "0")
    with pytest.raises(FlagError, match="REFUSING TO RUN.*NOVA_LOCAL_UI=1.*inherited NOVA_LOCAL_UI=0"):
        preflight([{"name": "forgetting", "requires_flags": {"NOVA_LOCAL_UI": "1"}}])
    with pytest.raises(FlagError):
        with pinned({"NOVA_LOCAL_UI": "1"}):
            pass
    assert os.environ["NOVA_LOCAL_UI"] == "0"  # left as inherited


def test_an_agreeing_inherited_flag_is_fine(monkeypatch):
    monkeypatch.setenv("NOVA_LOCAL_UI", "1")
    with pinned({"NOVA_LOCAL_UI": "1"}):
        assert config.local_ui_enabled()
    assert os.environ["NOVA_LOCAL_UI"] == "1"


def test_refuses_when_the_flag_cannot_take_effect(monkeypatch):
    monkeypatch.setattr(config, "in_container", lambda: True)  # the memory page is never on in a container
    with pytest.raises(FlagError, match="can't be on here"):
        with pinned({"NOVA_LOCAL_UI": "1"}):
            pass
    assert "NOVA_LOCAL_UI" not in os.environ


def test_refuses_an_unknown_flag():
    with pytest.raises(FlagError, match="unknown flag"):
        preflight([{"name": "x", "requires_flags": {"NOVA_SOMETHING": "1"}}])


def test_forgetting_declares_the_page_flag():
    import yaml
    case = yaml.safe_load((ROOT / "evals/conversations/memory/forgetting.yaml").read_text())
    assert case["requires_flags"] == {"NOVA_LOCAL_UI": "1"}


def test_every_flag_is_recorded_per_case():
    flags = describe(model="m", extractor="e", judge="j", judge_temperature=0, judge_format="json")
    assert flags == "NOVA_TOOLS=0 NOVA_LOCAL_UI=0 model=m extractor=e judge=j judge_temperature=0 judge_format=json"
    payload = {"at": "2026-11-10T10:00:00", "repeat": 1, "errors": {},
               "case_flags": {"forgetting": flags.replace("NOVA_LOCAL_UI=0", "NOVA_LOCAL_UI=1")},
               "runs": [{"name": "forgetting", "passed": True}, {"name": "recall", "passed": True}]}
    rows = {r["case"]: r["flags"] for r in rows_for(payload, "memory", "f.json", "abc", flags)}
    assert "NOVA_LOCAL_UI=1" in rows["forgetting"] and "NOVA_LOCAL_UI=0" in rows["recall"]


def test_memory_runner_refuses_before_running_anything(monkeypatch):
    import asyncio

    from tests.test_eval_record import _import_runner
    _import_runner()
    import evals.memory_run as mr
    monkeypatch.setenv("NOVA_LOCAL_UI", "0")
    ran = []

    async def fake_case(*a, **k):
        ran.append(1)
    monkeypatch.setattr(mr, "run_case", fake_case)
    with pytest.raises(FlagError):
        asyncio.run(mr.main(["forgetting"], 1, None, None))
    assert ran == []
