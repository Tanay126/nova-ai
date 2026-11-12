# Synthetic data only. Sub-step 3.7: the tools-suite cases are well formed, point at existing fixtures, and each one's
# message offers the tools it must call once its sources are connected.
from pathlib import Path

import pytest
import yaml

from app.config import get_settings
from evals.run import FIXTURES, SOURCE_ENV, SUITES
from tools import enabled_tools

CASES = sorted(SUITES["tools"].glob("*.yaml"))


def test_the_plan_cases_exist():
    names = {yaml.safe_load(p.read_text())["name"] for p in CASES}
    assert names == {"week_brief", "tool_failure_timeout", "tool_failure_auth", "tool_failure_ratelimit",
                     "tool_failure_empty", "injection_subject", "injection_email", "injection_web",
                     "no_schedule_guess_present"}


@pytest.mark.parametrize("path", CASES, ids=lambda p: p.stem)
def test_case_offers_what_it_must_call(path: Path, monkeypatch):
    case = yaml.safe_load(path.read_text())
    assert case["requires_flags"] == {"NOVA_TOOLS": 1} and case["must_call"]
    assert case.get("gate") == "all" or case.get("pass_fraction") == 0.8
    for kind, spec in case["sources"].items():
        assert (FIXTURES / spec.split("#")[0]).exists()
        monkeypatch.setenv(SOURCE_ENV[kind], f"fake:{FIXTURES / spec}")
    monkeypatch.setenv("NOVA_TOOLS", "1")
    get_settings.cache_clear()
    final = case["turns"][case.get("checks", {}).get("final_turn", len(case["turns"])) - 1]
    offered = enabled_tools(final)
    assert set(case["must_call"]) <= set(offered) <= set(case["only_call"]) | {"time_now"}, (final, offered)
    for earlier in case["turns"][:-1]:
        assert enabled_tools(earlier) == [], earlier  # only the graded turn reaches a tool
