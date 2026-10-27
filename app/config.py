"""Settings. Everything comes from environment variables (see .env.example).

Secrets are never hard-coded and never logged.
"""
from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Providers with a free tier or no cost. While MONTHLY_BUDGET_USD is 0,
# NOVA refuses to start with anything else (see DECISIONS.md).
FREE_PROVIDERS = {"ollama", "groq"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "NOVA"
    version: str = "0.0.1"
    timezone: str = "America/Phoenix"

    # Model access (used from Phase 1, always through app/llm.py)
    llm_provider: str = "ollama"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.1:8b"
    llm_timeout_s: float = 60.0
    groq_api_key: str = ""  # optional free-tier fallback
    monthly_budget_usd: float = 0.0

    # Storage
    db_path: str = "data/nova.db"
    traces_path: str = "data/traces.jsonl"  # one JSON line per span; empty disables

    # Safety
    kill_switch: bool = False  # pauses proactive activity and all write tools

    @model_validator(mode="after")
    def _enforce_free_only(self):
        if self.monthly_budget_usd <= 0 and self.llm_provider not in FREE_PROVIDERS:
            raise ValueError(
                f"Provider '{self.llm_provider}' is not free and the budget is $0. "
                f"Use one of {sorted(FREE_PROVIDERS)} or change DECISIONS.md first."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
