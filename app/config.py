"""Settings. Everything comes from environment variables (see .env.example).

Secrets are never hard-coded and never logged.
"""
import logging
import os
import re
from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Providers with a free tier or no cost. While MONTHLY_BUDGET_USD is 0,
# NOVA refuses to start with anything else (see DECISIONS.md).
FREE_PROVIDERS = {"ollama", "groq", "asu"}
# Settings that no longer do anything. Startup warns (never fails) if one is still set, naming what replaced it.
RETIRED = {"LLM_ROUTE_SENSITIVE_TO": "LANE_B_PROVIDER (asu | local | paid; DECISIONS.md 2026-11-11)"}

# Gateway models that think (slowly, at length) unless told not to. NOVA must never run one with
# thinking on by accident: 13.8s vs 1.7s for a one-line reply on qwen35-27b (2026-10-28).
THINKS_BY_DEFAULT = ("qwen35-", "qwen36-", "qwen38-")

# Lane B (email, calendar and other personal data; docs/phase3-plan.md section 4, DECISIONS.md 2026-11-11).
LANE_B_PROVIDERS = {"asu", "local", "paid"}
DECISIONS_PATH = Path(__file__).resolve().parent.parent / "DECISIONS.md"
RISK_ACCEPTED_MARKER = "risk accepted by Tanay, verbal evidence only, written confirmation unavailable"
PAID_PROVIDER_MARKER = "permanent lane-B provider decided"


def decision_recorded(marker: str, path: Path | None = None) -> bool:
    """True only if DECISIONS.md has a dated table row whose decision cell starts with `marker` (bold allowed).

    A row that only quotes the marker mid-sentence, like the 2026-11-11 row describing what a risk-acceptance
    decision would say, doesn't count. Case-sensitive. A missing file is False.
    """
    try:
        text = (path or DECISIONS_PATH).read_text(encoding="utf-8")
    except OSError:
        return False
    row = re.compile(r"^\|\s*\d{4}-\d{2}-\d{2}\s*\|\s*(?:\*\*)?\s*" + re.escape(marker), re.MULTILINE)
    return bool(row.search(text))


def asu_risk_accepted(path: Path | None = None) -> bool:
    return decision_recorded(RISK_ACCEPTED_MARKER, path)


def paid_provider_decided(path: Path | None = None) -> bool:
    return decision_recorded(PAID_PROVIDER_MARKER, path)


def thinking_off_problem(model: str, extra: dict) -> str | None:
    """A readable error if `model` would run with thinking on, else None."""
    if not model.startswith(THINKS_BY_DEFAULT):
        return None
    if (extra.get("chat_template_kwargs") or {}).get("enable_thinking") is False:
        return None
    return (f"Model '{model}' thinks by default and LLM_PRIMARY_EXTRA doesn't turn it off. Set "
            """LLM_PRIMARY_EXTRA='{"chat_template_kwargs": {"enable_thinking": false}}' in .env.""")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "NOVA"
    version: str = "0.0.1"
    timezone: str = "America/Phoenix"

    # Model access (used from Phase 1, always through app/llm.py)
    llm_provider: str = "ollama"  # "asu" = ASU Research Computing gateway (OpenAI-compatible, free)
    llm_primary_base_url: str = ""
    llm_primary_api_key: SecretStr = SecretStr("")
    llm_primary_model: str = ""
    llm_background_model: str = ""  # extraction, summaries, eval judge; empty = primary model
    llm_embedding_model: str = ""  # memory recall vectors (same gateway); empty = recall by recency only
    # Eval judge (evals pass it with --judge). Listed here so the startup add-on check covers it; empty skips it.
    llm_judge_model: str = "gpt-oss-120b"
    # Extra request fields for the primary model only, as JSON,
    # e.g. {"chat_template_kwargs": {"enable_thinking": false}}
    llm_primary_extra: dict = {}
    # Tried in order when the primary call fails: a second gateway model, then local Ollama.
    llm_fallback_model: str = ""  # same gateway unless LLM_FALLBACK_BASE_URL/API_KEY are set; empty skips
    llm_fallback_base_url: str = ""
    llm_fallback_api_key: SecretStr = SecretStr("")
    llm_local_fallback: str = "ollama"  # last resort; empty disables
    # Lane-B provider (3.8 onward reads this instead of assuming the ASU gateway). asu needs Tanay's dated
    # risk-acceptance row in DECISIONS.md; paid needs LANE_B_BUDGET_CAP > 0 (USD per month, lane B only) and a dated
    # permanent-provider row in DECISIONS.md.
    lane_b_provider: str = "local"
    lane_b_budget_cap: float = 0.0
    # At startup, read active gateway add-ons from GET /v1/models (app/addons.py). Tests turn it off.
    addon_check: bool = True
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.1:8b"
    llm_timeout_s: float = 60.0  # background calls: extractor, eval judge, embedding what was learned
    # Chat turns (sub-step 3.2a): each chat-model call gets this, capped by the per-turn deadline (app/deadline.py)
    chat_timeout_s: float = 20.0
    turn_deadline_s: float = 45.0
    groq_api_key: SecretStr = SecretStr("")  # optional free-tier fallback
    monthly_budget_usd: float = 0.0

    # Storage
    db_path: str = "data/nova.db"
    traces_path: str = "data/traces.jsonl"  # one JSON line per span; empty disables

    # Memory (Phase 2). Fernet key that encrypts sensitive memories at rest. Losing it loses them.
    memory_key: SecretStr = SecretStr("")

    # Safety
    kill_switch: bool = False  # pauses proactive activity and all write tools
    # Tools in chat (Phase 3). Off by default until sub-step 3.3 builds the capability statement in code: system.md
    # still says "You have no tools in this chat yet", and with this off a turn is byte-identical to before.
    nova_tools: bool = False
    # Tool-call probe (sub-step 3.2): one synthetic request per chat model at startup and at most every 10 minutes
    # from /health, so tools go only to models that can call them. Tests turn it off.
    tool_probe: bool = True
    # His notes folder (sub-step 3.4): plain Markdown files he edits by hand; todos are checkbox lines. Read-only tools.
    notes_dir: str = "data/notes"
    # Calendar, mail and web search sources (sub-step 3.6). Empty: not connected, and their tools are never offered.
    # Until real connectors exist (3.9 onward) the only kind is a synthetic fixture: "fake:<path.yaml>", optionally
    # "#<failure>" (timeout | auth | ratelimit | ratelimit_short | empty | partial) for the failure evals.
    calendar_source: str = ""
    mail_source: str = ""
    search_source: str = ""
    # The memory page (/memory) and its routes. Off unless NOVA_LOCAL_UI=1; never on inside a container.
    nova_local_ui: bool = False
    # Alexa channel (channels/alexa.py). Off unless ALEXA_ENABLED=1. It listens on its own port, which is the only
    # one the tunnel exposes; the main app (chat, history, memory page) stays on loopback, unreachable from outside.
    alexa_enabled: bool = False
    alexa_host: str = "127.0.0.1"
    alexa_port: int = 8001
    alexa_skill_id: str = ""  # requests for any other skill are refused
    alexa_allowed_user_ids: str = ""  # comma-separated Alexa userIds; empty = every turn refused, caller id logged
    alexa_soft_deadline_s: float = 6.5  # Alexa waits about 8 s; past this the reply is kept for "what did you find"

    @model_validator(mode="after")
    def _enforce_free_only(self):
        if self.monthly_budget_usd <= 0 and self.llm_provider not in FREE_PROVIDERS:
            raise ValueError(
                f"Provider '{self.llm_provider}' is not free and the budget is $0. "
                f"Use one of {sorted(FREE_PROVIDERS)} or change DECISIONS.md first."
            )
        if self.llm_provider == "asu":
            missing = [k for k in ("llm_primary_base_url", "llm_primary_api_key", "llm_primary_model")
                       if not getattr(self, k)]
            if missing:
                raise ValueError(f"LLM_PROVIDER=asu needs {', '.join(k.upper() for k in missing)} in .env.")
            if problem := thinking_off_problem(self.llm_primary_model, self.llm_primary_extra):
                raise ValueError(problem)
        for name in ("calendar_source", "mail_source", "search_source"):
            value = getattr(self, name)
            if value and not value.startswith("fake:"):
                raise ValueError(f"{name.upper()} must be empty or fake:<fixture.yaml>; real connectors come later.")
        if self.lane_b_provider not in LANE_B_PROVIDERS:
            raise ValueError(f"LANE_B_PROVIDER must be one of {sorted(LANE_B_PROVIDERS)}.")
        if self.lane_b_provider == "paid" and self.lane_b_budget_cap <= 0:
            raise ValueError("LANE_B_PROVIDER=paid needs LANE_B_BUDGET_CAP > 0 (see DECISIONS.md, decision 2).")
        if self.lane_b_provider == "paid" and not paid_provider_decided():
            raise ValueError(
                "LANE_B_PROVIDER=paid needs a dated DECISIONS.md row starting with "
                f'"{PAID_PROVIDER_MARKER}" (the permanent provider decision, due 2027-02-15). There is none.')
        if self.lane_b_provider == "asu" and not asu_risk_accepted():
            raise ValueError(
                "LANE_B_PROVIDER=asu needs a dated DECISIONS.md row starting with "
                f'"{RISK_ACCEPTED_MARKER}". There is none; 3.8 stays closed (DECISIONS.md 2026-11-11).')
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


def retired_settings(env_file: str | Path = ".env") -> list[str]:
    """Retired setting names still set in the environment or in .env. Reads key names only, never values."""
    names = {k.upper() for k in os.environ}
    try:
        from dotenv import dotenv_values
        names |= {k.upper() for k in dotenv_values(env_file)}
    except OSError:
        pass
    return [n for n in RETIRED if n in names]


def warn_retired(env_file: str | Path = ".env") -> list[str]:
    """Log one warning per retired setting that is still set. Never fails startup."""
    found = retired_settings(env_file)
    for name in found:
        logging.getLogger("nova.config").warning(
            "%s is retired and ignored. Use %s instead, and remove %s from .env.", name, RETIRED[name], name)
    return found


def in_container() -> bool:
    return Path("/.dockerenv").exists() or bool(os.environ.get("container"))


def local_ui_enabled() -> bool:
    """The memory page is on: NOVA_LOCAL_UI=1 and not inside a container. Chat only mentions the page when it is."""
    return get_settings().nova_local_ui and not in_container()
