"""LANE_B_PROVIDER and LANE_B_BUDGET_CAP startup checks (DECISIONS.md 2026-11-11)."""
import pytest

from app import config
from app.config import PAID_PROVIDER_MARKER, RISK_ACCEPTED_MARKER, Settings

HEADER = "| date | decision | why | status |\n|---|---|---|---|\n"
# The 2026-11-11 row quotes the marker as the wording a future decision must use; quoting it isn't accepting it.
QUOTED_ONLY = (HEADER + f'| 2026-11-11 | **No written RC confirmation.** Proceeding would be its own dated decision '
               f'("{RISK_ACCEPTED_MARKER}"), not a default. | why | decided |\n')
ACCEPTED = QUOTED_ONLY + f"| 2027-01-05 | **{RISK_ACCEPTED_MARKER}.** 3.8 may route lane B to ASU. | why | decided |\n"
# The 2026-11-11 plan row starts "Permanent lane-B provider plan": a plan, not the decision.
PLAN_ONLY = HEADER + ("| 2026-11-11 | **Permanent lane-B provider plan**: 2027-02-15 decide the "
                      f"provider; a later row will start with \"{PAID_PROVIDER_MARKER}\". | why | decided |\n")
PAID_DECIDED = PLAN_ONLY + (f"| 2027-02-15 | **{PAID_PROVIDER_MARKER}:** a paid API with zero retention. "
                            "| why | decided |\n")


@pytest.fixture(autouse=True)
def _no_lane_b_env(monkeypatch):
    for name in ("LANE_B_PROVIDER", "LANE_B_BUDGET_CAP"):
        monkeypatch.delenv(name, raising=False)


def decisions(monkeypatch, tmp_path, text):
    path = tmp_path / "DECISIONS.md"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(config, "DECISIONS_PATH", path)


def settings(**kw):
    return Settings(_env_file=None, **kw)


def test_local_is_the_default_and_needs_neither_check(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, None)  # no DECISIONS.md at all, budget cap 0
    s = settings()
    assert s.lane_b_provider == "local"
    assert s.lane_b_budget_cap == 0
    assert settings(lane_b_provider="local").lane_b_provider == "local"


def test_unknown_value_rejected():
    with pytest.raises(ValueError, match="LANE_B_PROVIDER must be one of"):
        settings(lane_b_provider="bedrock")


def test_paid_rejected_without_budget_cap(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, PAID_DECIDED)  # the decision exists; the cap alone must still block it
    with pytest.raises(ValueError, match="LANE_B_BUDGET_CAP > 0"):
        settings(lane_b_provider="paid")
    with pytest.raises(ValueError, match="LANE_B_BUDGET_CAP > 0"):
        settings(lane_b_provider="paid", lane_b_budget_cap=-5)


def test_paid_rejected_without_permanent_provider_row(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, PLAN_ONLY)  # the plan row and a quoted marker aren't the decision
    with pytest.raises(ValueError, match=PAID_PROVIDER_MARKER):
        settings(lane_b_provider="paid", lane_b_budget_cap=20)


def test_paid_rejected_when_decisions_file_missing(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, None)
    with pytest.raises(ValueError, match=PAID_PROVIDER_MARKER):
        settings(lane_b_provider="paid", lane_b_budget_cap=20)


def test_paid_rejected_by_the_real_decisions_file_today():
    """No permanent provider is decided yet (due 2027-02-15): the repo's DECISIONS.md must keep paid closed."""
    assert not config.paid_provider_decided()
    with pytest.raises(ValueError, match=PAID_PROVIDER_MARKER):
        settings(lane_b_provider="paid", lane_b_budget_cap=20)


def test_paid_accepted_with_budget_cap_and_decision(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, PAID_DECIDED)
    assert settings(lane_b_provider="paid", lane_b_budget_cap=20).lane_b_provider == "paid"


def test_one_markers_row_doesnt_open_the_other(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, ACCEPTED)
    with pytest.raises(ValueError, match=PAID_PROVIDER_MARKER):
        settings(lane_b_provider="paid", lane_b_budget_cap=20)
    decisions(monkeypatch, tmp_path, PAID_DECIDED)
    with pytest.raises(ValueError, match="LANE_B_PROVIDER=asu"):
        settings(lane_b_provider="asu")


def test_asu_rejected_without_risk_acceptance_row(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, HEADER)
    with pytest.raises(ValueError, match="LANE_B_PROVIDER=asu"):
        settings(lane_b_provider="asu")


def test_asu_rejected_when_marker_is_only_quoted(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, QUOTED_ONLY)
    with pytest.raises(ValueError, match="LANE_B_PROVIDER=asu"):
        settings(lane_b_provider="asu")


def test_asu_rejected_when_decisions_file_missing(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, None)
    with pytest.raises(ValueError, match="LANE_B_PROVIDER=asu"):
        settings(lane_b_provider="asu")


def test_asu_rejected_by_the_real_decisions_file_today():
    """No risk acceptance is recorded yet (2026-11-11): the repo's own DECISIONS.md must keep asu closed."""
    assert not config.asu_risk_accepted()
    with pytest.raises(ValueError, match="LANE_B_PROVIDER=asu"):
        settings(lane_b_provider="asu")


def test_asu_accepted_with_dated_risk_acceptance_row(monkeypatch, tmp_path):
    decisions(monkeypatch, tmp_path, ACCEPTED)
    assert settings(lane_b_provider="asu").lane_b_provider == "asu"
