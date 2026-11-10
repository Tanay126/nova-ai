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
    # explicit time and date questions only; never a bare "today", "tomorrow" or "week"
    triggers=(
        r"\bwhat(?:'s| is)? (?:the )?(?:current )?time(?: is it)?\b",  # what time is it, what's the time
        r"\bwhat (?:day|date) is (?:it|today)\b",  # what day is it, what date is today
        r"\bwhat(?:'s| is) (?:today'?s|the) date\b",  # what's today's date, what is the date
        r"\btoday'?s date\b",
        r"\bwhat day of the (?:week|month)\b",
        r"\b(?:current|exact) (?:time|date)\b",
    ),
)
async def time_now(inp: Input, ctx: ToolContext) -> str:
    now = ctx.clock()
    monday = (now - timedelta(days=now.weekday())).date()
    sunday = monday + timedelta(days=6)
    week = f"{monday:%A} {monday.day} {monday:%B} to {sunday:%A} {sunday.day} {sunday:%B %Y}"
    return f"Now: {format_now(now)}. This week: {week}."
