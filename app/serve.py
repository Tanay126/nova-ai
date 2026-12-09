"""Run NOVA: the main app on loopback, plus the Alexa app on its own port when ALEXA_ENABLED=1.

    uv run python -m app.serve

Both run in one process, so they share one store and one MemoryKeeper (its lock serialises learning). The tunnel
points only at ALEXA_PORT; the main app's port is never exposed.
"""
import asyncio

import uvicorn

from app.config import get_settings


async def main() -> None:
    s = get_settings()
    servers = [uvicorn.Server(uvicorn.Config("app.main:app", host="127.0.0.1", port=8000))]
    if s.alexa_enabled:
        servers.append(uvicorn.Server(uvicorn.Config("channels.alexa:alexa_app", host=s.alexa_host,
                                                     port=s.alexa_port, proxy_headers=False)))
    await asyncio.gather(*(srv.serve() for srv in servers))


if __name__ == "__main__":
    asyncio.run(main())
