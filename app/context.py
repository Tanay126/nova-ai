"""Builds the messages sent to the model for one turn.

The system prompt is app/prompts/system.md with its placeholders filled in:
{profile} from data/profile.md (personal, never committed), {memories}
(empty until Phase 2), and {now} in his timezone. Recent turns follow it.
"""
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import get_settings

PROMPT_PATH = Path(__file__).parent / "prompts" / "system.md"
NO_PROFILE = "Nothing yet beyond his name, Tanay."
NO_MEMORIES = "None yet."
MAX_TURNS = 20  # recent messages kept; an 8B model's context is small


def format_now(now: datetime) -> str:
    # e.g. "Tuesday 27 October 2026, 9:05 AM (America/Phoenix)"
    return f"{now:%A} {now.day} {now:%B %Y}, {now:%I:%M %p}".replace(", 0", ", ") + f" ({now.tzinfo})"


def load_profile(path: str | Path | None = None) -> str:
    p = Path(path) if path else Path(get_settings().db_path).parent / "profile.md"
    text = p.read_text().strip() if p.exists() else ""
    return text or NO_PROFILE


def system_prompt(now: datetime | None = None, profile: str | None = None, memories: str | None = None) -> str:
    now = now or datetime.now(ZoneInfo(get_settings().timezone))
    # str.replace, not str.format, so braces in the profile can't break it
    return (
        PROMPT_PATH.read_text()
        .replace("{profile}", profile if profile is not None else load_profile())
        .replace("{memories}", memories or NO_MEMORIES)
        .replace("{now}", format_now(now))
    )


def build_messages(user_text: str, history: list[dict] | None = None, now: datetime | None = None,
                   profile: str | None = None) -> list[dict]:
    recent = [{"role": m["role"], "content": m["content"]} for m in (history or [])][-MAX_TURNS:]
    return [
        {"role": "system", "content": system_prompt(now, profile)},
        *recent,
        {"role": "user", "content": user_text},
    ]
