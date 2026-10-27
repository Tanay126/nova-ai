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
