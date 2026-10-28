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


def test_unknown_sensitive_route_rejected():
    with pytest.raises(ValueError, match="LLM_ROUTE_SENSITIVE_TO"):
        Settings(llm_route_sensitive_to="anywhere")


def test_thinking_model_without_extra_refuses_to_start():
    with pytest.raises(ValueError, match="LLM_PRIMARY_EXTRA"):
        Settings(_env_file=None, llm_provider="asu", llm_primary_base_url="http://x", llm_primary_api_key="k",
                 llm_primary_model="qwen35-27b", llm_primary_extra={})


def test_thinking_model_with_thinking_off_starts():
    s = Settings(llm_provider="asu", llm_primary_base_url="http://x", llm_primary_api_key="k",
                 llm_primary_model="qwen35-27b",
                 llm_primary_extra={"chat_template_kwargs": {"enable_thinking": False}})
    assert s.llm_primary_model == "qwen35-27b"
