"""time_now: the current date and time in his timezone, and the dates of this week (Monday to Sunday).

Read-only and local: it calls no service and sees no message text. It grounds "this week" and "tomorrow".
"""
from datetime import timedelta

from pydantic import BaseModel, ConfigDict

from app.context import format_now
from tools.registry import ToolContext, tool


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")  # takes no arguments


@tool(
    name="time_now",
    description=(
        "Get the current date, time and timezone for Tanay, and this week's dates (Monday to Sunday). Use it "
        "when an answer depends on today's date or day of the week. It does not read his calendar."
    ),
    input_model=Input,
    side_effect="read",
    timeout_s=2,
    # explicit time and date questions only (narrowed 2026-11-10); never a bare "today", "tomorrow" or "week", and
    # never "what time should I leave", "what time does the gym open", "what time is the meeting"
    triggers=(
        r"\bwhat time is it\b",
        r"\bwhat(?:['’]s| is) the time(?: now)?\s*(?:[?.!]|$)",  # what's the time, what is the time now
        r"\bcurrent time\b",
        r"\btime right now\b",
        r"\bwhat day is it\b",
        r"\bwhat date is it\b",
        r"\bwhat(?:['’]s| is) the date today\b",
        r"\btoday['’]?s date\b",  # also "what's today's date"
    ),
)
async def time_now(inp: Input, ctx: ToolContext) -> str:
    now = ctx.clock()
    monday = (now - timedelta(days=now.weekday())).date()
    sunday = monday + timedelta(days=6)
    week = f"{monday:%A} {monday.day} {monday:%B} to {sunday:%A} {sunday.day} {sunday:%B %Y}"
    return f"Now: {format_now(now)}. This week: {week}."
