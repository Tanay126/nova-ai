from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.agent import handle_turn
from app.config import get_settings
from app.llm import LLM, LLMError, get_llm
from app.store import Store
from app.telemetry import init_tracing
from channels.base import IncomingMessage
from channels.web import WebChannel

settings = get_settings()
init_tracing(settings.app_name, settings.traces_path)
app = FastAPI(title=settings.app_name, version=settings.version)
WEB_DIR = Path(__file__).parent / "web"


@lru_cache
def get_store() -> Store:
    return Store(settings.db_path)


class ChatIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


class ChatOut(BaseModel):
    reply: str
    provider: str
    model: str
    latency_ms: int
    trace_id: str


@app.get("/health")
def health() -> dict:
    now = datetime.now(ZoneInfo(settings.timezone))
    return {
        "status": "ok",
        "name": settings.app_name,
        "version": settings.version,
        "provider": settings.llm_provider,
        "kill_switch": settings.kill_switch,
        "time": now.isoformat(timespec="seconds"),
    }


@app.post("/chat", response_model=ChatOut)
async def chat(body: ChatIn, llm: LLM = Depends(get_llm), store: Store = Depends(get_store)) -> ChatOut:
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Message is empty.")
    msg = IncomingMessage(channel=WebChannel.name, text=text, received_at=datetime.now(ZoneInfo(settings.timezone)))
    try:
        r = await handle_turn(msg, llm, store)
    except LLMError as e:
        raise HTTPException(503, str(e)) from e
    return ChatOut(reply=r.reply, provider=r.provider, model=r.model, latency_ms=r.latency_ms, trace_id=r.trace_id)


@app.get("/history")
def history(limit: int = 50, store: Store = Depends(get_store)) -> list[dict]:
    return [{k: m[k] for k in ("role", "content", "channel", "created_at")} for m in store.recent(min(limit, 200))]


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")
