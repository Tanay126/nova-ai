import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app


def test_health_ok():
    r = TestClient(app).get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["name"] == "NOVA"


def test_paid_provider_rejected_at_zero_budget():
    with pytest.raises(ValueError):
        Settings(llm_provider="anthropic", monthly_budget_usd=0)


def test_free_provider_accepted():
    assert Settings(llm_provider="groq", monthly_budget_usd=0).llm_provider == "groq"


def test_asu_provider_needs_url_key_and_model():
    with pytest.raises(ValueError, match="LLM_PRIMARY_MODEL"):
        Settings(llm_provider="asu", llm_primary_base_url="http://x", llm_primary_api_key="k",
                 llm_primary_model="", monthly_budget_usd=0)


def test_retired_sensitive_route_is_ignored_even_with_any_value(monkeypatch):
    monkeypatch.setenv("LLM_ROUTE_SENSITIVE_TO", "anywhere")
    s = Settings(_env_file=None)  # starts: the old setting no longer validates or does anything
    assert not hasattr(s, "llm_route_sensitive_to")


def test_thinking_model_without_extra_refuses_to_start():
    with pytest.raises(ValueError, match="LLM_PRIMARY_EXTRA"):
        Settings(_env_file=None, llm_provider="asu", llm_primary_base_url="http://x", llm_primary_api_key="k",
                 llm_primary_model="qwen35-27b", llm_primary_extra={})


def test_thinking_model_with_thinking_off_starts():
    s = Settings(llm_provider="asu", llm_primary_base_url="http://x", llm_primary_api_key="k",
                 llm_primary_model="qwen35-27b",
                 llm_primary_extra={"chat_template_kwargs": {"enable_thinking": False}})
    assert s.llm_primary_model == "qwen35-27b"


def test_startup_warns_when_the_retired_route_is_in_dotenv(tmp_path, monkeypatch, caplog):
    from app.config import warn_retired
    import logging
    monkeypatch.delenv("LLM_ROUTE_SENSITIVE_TO", raising=False)
    env = tmp_path / ".env"
    env.write_text("TIMEZONE=America/Phoenix\nLLM_ROUTE_SENSITIVE_TO=VALUE-NEVER-LOGGED-7a\n")
    caplog.set_level(logging.WARNING, logger="nova.config")
    assert warn_retired(env) == ["LLM_ROUTE_SENSITIVE_TO"]
    assert "LLM_ROUTE_SENSITIVE_TO is retired and ignored" in caplog.text and "LANE_B_PROVIDER" in caplog.text
    assert "VALUE-NEVER-LOGGED-7a" not in caplog.text


def test_startup_warns_when_the_retired_route_is_in_the_environment(tmp_path, monkeypatch, caplog):
    from app.config import warn_retired
    import logging
    monkeypatch.setenv("LLM_ROUTE_SENSITIVE_TO", "local")
    caplog.set_level(logging.WARNING, logger="nova.config")
    assert warn_retired(tmp_path / "absent.env") == ["LLM_ROUTE_SENSITIVE_TO"]


def test_no_warning_when_the_retired_route_is_gone(tmp_path, monkeypatch, caplog):
    from app.config import warn_retired
    import logging
    monkeypatch.delenv("LLM_ROUTE_SENSITIVE_TO", raising=False)
    env = tmp_path / ".env"
    env.write_text("LANE_B_PROVIDER=local\n")
    caplog.set_level(logging.WARNING, logger="nova.config")
    assert warn_retired(env) == [] and caplog.text == ""


def test_env_example_no_longer_names_the_retired_route():
    from pathlib import Path
    assert "LLM_ROUTE_SENSITIVE_TO" not in (Path(__file__).parent.parent / ".env.example").read_text()
