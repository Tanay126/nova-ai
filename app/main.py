from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app import addons, memory_page, probe
from app.agent import LEARNING, handle_turn
from app.config import get_settings, warn_retired
from app.deps import get_memory, get_store
from app.llm import LLM, LLMError, get_lane_b_llm, get_llm
from app.store import Store
from app.telemetry import init_tracing
from channels.base import IncomingMessage
from channels.web import WebChannel
from memory.learn import MemoryKeeper

settings = get_settings()
init_tracing(settings.app_name, settings.traces_path)


@asynccontextmanager
async def lifespan(_: FastAPI):
    warn_retired()  # e.g. LLM_ROUTE_SENSITIVE_TO: a warning naming its replacement, never a failed start
    if settings.addon_check and settings.llm_provider == "asu":
        addons.STATUS = await addons.check(settings)  # logs a warning per model with an active add-on
    if settings.tool_probe:
        try:
            await probe.refresh(app.dependency_overrides.get(get_llm, get_llm)())  # never raises
        except LLMError:
            pass  # a misconfigured model is reported by /health, not fatal at startup
    yield


app = FastAPI(title=settings.app_name, version=settings.version, lifespan=lifespan)
app.include_router(memory_page.router)
WEB_DIR = Path(__file__).parent / "web"


_learning: set = set()  # keep references so in-flight learning tasks aren't garbage-collected


class ChatIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class ChatOut(BaseModel):
    reply: str
    provider: str
    model: str
    latency_ms: int
    trace_id: str


@app.get("/health")
async def health(refresh_tools: bool = False, llm: LLM = Depends(get_llm)):
    now = datetime.now(ZoneInfo(settings.timezone))
    ok, gateway_addons = addons.health()
    tools = await _tools_health(llm, refresh_tools)
    status = "fail" if not ok else ("degraded" if tools["state"] == "degraded" else "ok")
    body = {
        "status": status,
        "name": settings.app_name,
        "version": settings.version,
        "provider": settings.llm_provider,
        "kill_switch": settings.kill_switch,
        "time": now.isoformat(timespec="seconds"),
        "gateway_addons": gateway_addons,
        "tools": tools,
        "learning": {"failed_hidden": LEARNING["failed_hidden"]},  # a number only
    }
    return body if ok else JSONResponse(body, status_code=503)


async def _tools_health(llm: LLM, refresh: bool) -> dict:
    """Capability map (model, tools_ok, age, reason; never content). Probes are refreshed when older than the TTL,
    or on ?refresh_tools=1. Degraded when tools are on and no model passed; never failing when tools are off."""
    s = get_settings()
    if s.tool_probe:
        await probe.refresh(llm, force=refresh)
    models = probe.capability_map(llm)
    if not s.nova_tools:
        state = "off"
    else:
        state = "ok" if any(m["tools_ok"] for m in models) else "degraded"
    from tools import PRECHECK  # how often the per-turn pre-check offered tools: counts only
    return {"enabled": s.nova_tools, "state": state, "ttl_s": int(probe.PROBE_TTL_S), "models": models,
            "precheck": dict(PRECHECK)}


@app.post("/chat", response_model=ChatOut)
async def chat(body: ChatIn, llm: LLM = Depends(get_llm), store: Store = Depends(get_store),
               memory: MemoryKeeper = Depends(get_memory), lane_b: LLM = Depends(get_lane_b_llm)) -> ChatOut:
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Message is empty.")
    msg = IncomingMessage(channel=WebChannel.name, text=text, received_at=datetime.now(ZoneInfo(settings.timezone)))
    try:
        r = await handle_turn(msg, llm, store, memory, lane_b)
    except LLMError as e:
        raise HTTPException(503, str(e)) from e
    if r.memory_task:
        _learning.add(r.memory_task)
        r.memory_task.add_done_callback(_learning.discard)
    return ChatOut(reply=r.reply, provider=r.provider, model=r.model, latency_ms=r.latency_ms, trace_id=r.trace_id)


@app.get("/history")
def history(limit: int = 50, store: Store = Depends(get_store)) -> list[dict]:
    # a pending row's learning never finished (NOVA stopped mid-turn, or learning failed): it stays out of prompts
    return [{k: m[k] for k in ("role", "content", "channel", "created_at")} | {"pending": bool(m["pending"])}
            for m in store.recent(min(limit, 200))]


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")
