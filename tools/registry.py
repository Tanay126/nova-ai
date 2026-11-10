"""The tool registry: every tool NOVA can call, with its schema, side effect and timeout.

Phase 3 is read-only: the registry refuses to register any tool whose side_effect isn't "read" (the confirmation
policy is enforced here, in code, not in the prompt). Running a tool never raises: every failure becomes one
readable line for the model ("time_now didn't answer within 15s; nothing was changed."), and the outcome carries a
redacted summary for tool_log (tool, arguments with free text replaced by length and keyed hash, ok or error class,
result size, latency). Tool results are never logged or stored; they live only in the turn's loop.
"""
import asyncio
import enum
import hashlib
import hmac
import json
import re
import secrets
import time
import typing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, ValidationError

from app import deadline

SIDE_EFFECTS = ("read", "reversible", "irreversible")
ALLOWED_SIDE_EFFECTS = ("read",)  # Phase 3: read-only. Phase 4 adds the confirm step before widening this.
DEFAULT_TIMEOUT_S = 15.0
MAX_TIMEOUT_S = 60.0
MAX_RESULT_CHARS = 4000  # longer results are cut, and the model is told so
NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# Trigger patterns name the tool's domain explicitly ("what time is it", "am I free"); a pattern that fires on a bare
# time word would offer tools on ordinary chat, so the registry refuses it.
BARE_TIME_WORDS = ("today", "tomorrow", "tonight", "yesterday", "week", "this week", "next week", "weekend", "now",
                   "later", "morning", "evening", "friday", "monday", "day", "time", "date")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?([+-]\d{2}:?\d{2}|Z)?)?$")


class ToolError(Exception):
    """A tool failed in a way the model should hear about. The message is one readable line, never a secret or
    raw content. `transient=True` gets one retry."""

    def __init__(self, message: str, *, transient: bool = False):
        super().__init__(message)
        self.transient = transient


class RegistryError(ValueError):
    """A tool definition the registry refuses (wrong side effect, bad name, duplicate)."""


@dataclass
class ToolContext:
    """What a tool may know about the turn. No message text, no memories."""
    timezone: str
    clock: Callable[[], datetime]  # timezone-aware "now" in his timezone; tests freeze it
    trace_id: str = ""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_model: type[BaseModel]
    fn: Callable[[BaseModel, ToolContext], Awaitable[Any]]
    side_effect: str = "read"
    timeout_s: float = DEFAULT_TIMEOUT_S
    lane: str = "A"  # A: may go to the gateway; B: personal data (section 4 of the Phase 3 plan)
    # Regexes (case-insensitive) on his current typed message that make this tool worth offering this turn
    # (sub-step 3.3 pre-check). No triggers: never offered.
    triggers: tuple[str, ...] = ()

    def matches(self, text: str) -> bool:
        return any(re.search(p, text, re.I) for p in self.triggers)

    def schema(self) -> dict:
        """OpenAI-style function schema, as the chat completions API takes it."""
        params = self.input_model.model_json_schema()
        params.pop("title", None)
        params.setdefault("properties", {})
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": params}}


class Registry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, t: Tool) -> Tool:
        if not NAME.match(t.name):
            raise RegistryError(f"Tool name '{t.name}' must be lowercase letters, digits and underscores.")
        if t.side_effect not in SIDE_EFFECTS:
            raise RegistryError(f"Tool '{t.name}': side_effect must be one of {SIDE_EFFECTS}.")
        if t.side_effect not in ALLOWED_SIDE_EFFECTS:
            raise RegistryError(f"Tool '{t.name}' is '{t.side_effect}'; only read tools can be registered in "
                                "Phase 3.")
        if not t.description.strip():
            raise RegistryError(f"Tool '{t.name}' needs a description written for the model.")
        if not (0 < t.timeout_s <= MAX_TIMEOUT_S):
            raise RegistryError(f"Tool '{t.name}': timeout_s must be between 0 and {MAX_TIMEOUT_S:.0f}.")
        if t.lane not in ("A", "B"):
            raise RegistryError(f"Tool '{t.name}': lane must be 'A' or 'B'.")
        for p in t.triggers:
            try:
                rx = re.compile(p, re.I)
            except re.error as e:
                raise RegistryError(f"Tool '{t.name}': trigger {p!r} isn't a valid pattern ({e}).") from e
            if bare := [w for w in BARE_TIME_WORDS if rx.search(w)]:
                raise RegistryError(f"Tool '{t.name}': trigger {p!r} fires on a bare time word ({bare[0]!r}); "
                                    "name the tool's domain explicitly.")
        if t.name in self._tools:
            raise RegistryError(f"Tool '{t.name}' is already registered.")
        self._tools[t.name] = t
        return t

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def schemas(self, names: list[str] | None = None) -> list[dict]:
        return [self._tools[n].schema() for n in (names if names is not None else self.names())]


REGISTRY = Registry()


def tool(*, name: str, description: str, input_model: type[BaseModel], side_effect: str = "read",
         timeout_s: float = DEFAULT_TIMEOUT_S, lane: str = "A", triggers: tuple[str, ...] = (),
         registry: Registry | None = None):
    """Decorator: register an async tool function `fn(inp, ctx) -> str`."""
    def wrap(fn):
        (registry or REGISTRY).register(Tool(name, description, input_model, fn, side_effect, timeout_s, lane,
                                             tuple(triggers)))
        return fn
    return wrap


# --- running a tool --------------------------------------------------------------------------------------------

@dataclass
class ToolOutcome:
    """The result of one tool call. `text` goes to the model only (never stored or logged); the rest is the
    redacted summary tool_log keeps."""
    tool: str  # the registered name, or "<unknown>" / "<invalid>" for a name the model made up
    ok: bool
    text: str = field(repr=False)
    error: str = ""  # error class: unknown_tool | invalid_args | timeout | deadline | tool_error | exception
    args: dict = field(default_factory=dict)  # redacted
    result_chars: int = 0
    latency_ms: int = 0
    attempts: int = 1


async def run_tool(registry: Registry, name: str, arguments: dict, ctx: ToolContext,
                   allowed: list[str] | None = None) -> ToolOutcome:
    """Validate, run with a timeout (one retry on a timeout or transient ToolError), and return an outcome.
    Never raises."""
    start = time.perf_counter()
    t = registry.get(name) if (allowed is None or name in allowed) else None
    if t is None:
        logged = name if NAME.match(name or "") else "<invalid>"
        return _done(start, ToolOutcome(logged, False, f"There's no tool called '{_safe(name)}' here. Use only the "
                                        "tools you were given.", "unknown_tool", _keys_only(arguments)))
    if "_unparsed" in arguments:
        return _done(start, ToolOutcome(t.name, False, f"The arguments for {t.name} weren't valid JSON; nothing "
                                        "was run.", "invalid_args", {"_unparsed": _free_text(str(
                                            arguments["_unparsed"]))}))
    try:
        inp = t.input_model.model_validate(arguments)
    except ValidationError as e:
        fields = ", ".join(sorted({".".join(str(p) for p in err["loc"]) or "(input)" for err in e.errors()}))
        return _done(start, ToolOutcome(t.name, False, f"The arguments for {t.name} didn't fit its schema "
                                        f"(check: {fields}); nothing was run.", "invalid_args",
                                        _keys_only(arguments)))
    args = redact_args(inp)
    attempts = 0
    while True:
        attempts += 1
        left = deadline.left()  # inside a chat turn: never wait past the turn deadline
        if left is not None and left < deadline.MIN_CALL_S:
            out = ToolOutcome(t.name, False, f"{t.name} wasn't run: this turn ran out of time; nothing was changed.",
                              "deadline", args)
            break
        timeout = t.timeout_s if left is None else min(t.timeout_s, left)
        try:
            result = await asyncio.wait_for(t.fn(inp, ctx), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            if attempts < 2:
                continue
            out = ToolOutcome(t.name, False, f"{t.name} didn't answer within {timeout:g}s; nothing was "
                              "changed.", "timeout", args)
        except ToolError as e:
            if e.transient and attempts < 2:
                continue
            out = ToolOutcome(t.name, False, str(e) or f"{t.name} failed; nothing was changed.", "tool_error", args)
        except Exception as e:  # noqa: BLE001 - a tool bug becomes a readable line, never a crashed turn
            out = ToolOutcome(t.name, False, f"{t.name} failed ({type(e).__name__}); nothing was changed.",
                              "exception", args)
        else:
            text = result if isinstance(result, str) else json.dumps(result, separators=(",", ":"), default=str)
            size = len(text)
            if size > MAX_RESULT_CHARS:
                text = text[:MAX_RESULT_CHARS] + f"\n[cut: {size - MAX_RESULT_CHARS} more characters not shown]"
            out = ToolOutcome(t.name, True, text, "", args, result_chars=size)
        break
    out.attempts = attempts
    return _done(start, out)


def _done(start: float, out: ToolOutcome) -> ToolOutcome:
    out.latency_ms = int((time.perf_counter() - start) * 1000)
    return out


def _safe(name: Any) -> str:
    s = str(name)
    return s if NAME.match(s) else "(an invalid name)"


# --- redaction for tool_log ------------------------------------------------------------------------------------

_PROCESS_KEY = secrets.token_bytes(32)


def _hash_key() -> bytes:
    """MEMORY_KEY when set (hashes match across restarts), else a random key for this process."""
    from app.config import get_settings
    return get_settings().memory_key.get_secret_value().encode() or _PROCESS_KEY


def _free_text(value: str) -> str:
    """Free text becomes its length and a keyed hash: equal inputs can be matched, the text can't be read back,
    and a short word can't be found by hashing guesses without the key."""
    digest = hmac.new(b"nova-tool-log:" + _hash_key(), value.encode(), hashlib.sha256).hexdigest()[:12]
    return f"<text len={len(value)} h={digest}>"


def _keys_only(arguments: Any) -> dict:
    if not isinstance(arguments, dict):
        return {"_args": f"<{type(arguments).__name__}>"}
    return {(k if NAME.match(str(k)) else "<key>"): "<unchecked>" for k in list(arguments)[:20]}


def _is_enum(annotation: Any) -> bool:
    if annotation is None:
        return False
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        return True
    if typing.get_origin(annotation) is typing.Literal:
        return True
    return any(_is_enum(a) for a in typing.get_args(annotation))


def _redact_value(value: Any, keep_text: bool) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return value if keep_text or ISO_DATE.match(value) else _free_text(value)
    if isinstance(value, (list, tuple, set)):
        return f"<list n={len(value)}>"
    if isinstance(value, dict):
        return f"<object n={len(value)}>"
    if isinstance(value, BaseModel):
        return redact_args(value)
    return f"<{type(value).__name__}>"


def redact_args(inp: BaseModel) -> dict:
    """Validated arguments with dates, numbers, booleans and enum/Literal values kept, and free text replaced."""
    out = {}
    for name, info in type(inp).model_fields.items():
        out[name] = _redact_value(getattr(inp, name), keep_text=_is_enum(info.annotation))
    return out
