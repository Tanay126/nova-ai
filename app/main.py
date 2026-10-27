from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import FastAPI

from app.config import get_settings

settings = get_settings()
app = FastAPI(title=settings.app_name, version=settings.version)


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
