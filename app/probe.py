"""Tool-call probe (Phase 3, sub-step 3.2): which chat models can actually call tools.

Each chat model in the chain gets one synthetic request: a fixed question and one harmless fake tool
(`get_probe_value`, no arguments). It passes if the reply holds a well-formed call to that tool with valid JSON
arguments within PROBE_TIMEOUT_S. No personal data, no system prompt, no memories; gateway requests carry the
add-ons-off header like every other request (app/llm.py).

Results are kept in memory per model (tools_ok, when checked, reason on failure) for PROBE_TTL_S, refreshed at
startup, at most once per TTL from /health, on demand by a tool turn, and by a manual refresh
(/health?refresh_tools=1). A model gets tools only if its probe passed: an unprobed or failed model, including
the local Ollama model, answers without tools.
"""
import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from app.llm import LLM, FallbackLLM, LLMError

PROBE_TOOL_NAME = "get_probe_value"
PROBE_TOOL = {"type": "function", "function": {
    "name": PROBE_TOOL_NAME,
    "description": "Returns the probe value. Call it to answer any question about the probe value.",
    "parameters": {"type": "object", "properties": {}, "required": []}}}
PROBE_MESSAGES = [{"role": "user", "content": "What is the probe value? Use the tool to find out."}]
PROBE_TIMEOUT_S = 15.0
PROBE_TTL_S = 600.0  # 10 minutes
MAX_REASON = 160


@dataclass
class Capability:
    model: str
    provider: str
    tools_ok: bool
    checked_at: float  # time.monotonic() when checked
    checked_at_utc: str
    reason: str = ""  # why it failed; never content
    latency_ms: int = 0

    def age_s(self, now: float | None = None) -> float:
        return (now if now is not None else time.monotonic()) - self.checked_at


CAPABILITIES: dict[str, Capability] = {}
_locks: dict[str, asyncio.Lock] = {}


def key(model: LLM) -> str:
    return f"{getattr(model, 'provider', '?')}:{getattr(model, 'model', '?')}"


def chain_of(llm: LLM) -> list[LLM]:
    return list(llm.chain) if isinstance(llm, FallbackLLM) else [llm]


def judge(reply) -> tuple[bool, str]:
    """(passed, reason) for a probe reply."""
    calls = reply.tool_calls or []
    if not calls:
        return False, "no tool call in the reply"
    call = calls[0]
    if call.name != PROBE_TOOL_NAME:
        return False, "called a tool that wasn't offered"
    if not isinstance(call.arguments, dict) or "_unparsed" in call.arguments:
        return False, "tool call arguments weren't valid JSON"
    if call.arguments:
        return False, "tool call had arguments the tool doesn't take"
    return True, ""


async def probe_model(model: LLM, timeout_s: float = PROBE_TIMEOUT_S) -> Capability:
    """Send the synthetic probe to one model. Never raises."""
    start = time.monotonic()
    try:
        reply = await asyncio.wait_for(model.chat([dict(m) for m in PROBE_MESSAGES], [PROBE_TOOL]), timeout_s)
        ok, reason = judge(reply)
    except (asyncio.TimeoutError, TimeoutError):
        ok, reason = False, f"no answer within {timeout_s:g}s"
    except LLMError as e:
        ok, reason = False, f"request failed: {str(e)[:MAX_REASON]}"
    except Exception as e:  # noqa: BLE001 - a probe never crashes startup or /health
        ok, reason = False, f"probe error ({type(e).__name__})"
    now = time.monotonic()
    return Capability(getattr(model, "model", "?"), getattr(model, "provider", "?"), ok, now,
                      datetime.now(timezone.utc).isoformat(timespec="seconds"), reason, int((now - start) * 1000))


def fresh(model: LLM, ttl_s: float = PROBE_TTL_S) -> Capability | None:
    cap = CAPABILITIES.get(key(model))
    return cap if cap and cap.age_s() < ttl_s else None


async def ensure(model: LLM, *, force: bool = False) -> Capability:
    """This model's capability, probing it if unknown, older than the TTL, or `force`."""
    k = key(model)
    lock = _locks.setdefault(k, asyncio.Lock())
    async with lock:
        cap = None if force else fresh(model)
        if cap is None:
            cap = await probe_model(model)
            CAPABILITIES[k] = cap
        return cap


async def refresh(llm: LLM, *, force: bool = False) -> list[Capability]:
    """Probe every model in the chain (concurrently) that is unknown, stale, or all of them if `force`."""
    return list(await asyncio.gather(*(ensure(m, force=force) for m in chain_of(llm))))


async def can_call_tools(model: LLM) -> bool:
    return (await ensure(model)).tools_ok


def capability_map(llm: LLM) -> list[dict]:
    """For /health: model, tools_ok, age, reason. Never content."""
    now = time.monotonic()
    out = []
    for m in chain_of(llm):
        cap = CAPABILITIES.get(key(m))
        out.append({"model": getattr(m, "model", "?"), "provider": getattr(m, "provider", "?"),
                    "tools_ok": cap.tools_ok if cap else None,
                    "checked_at": cap.checked_at_utc if cap else None,
                    "age_s": round(cap.age_s(now)) if cap else None,
                    "reason": (cap.reason if cap else "not probed yet")})
    return out


def reset() -> None:
    CAPABILITIES.clear()
    _locks.clear()
