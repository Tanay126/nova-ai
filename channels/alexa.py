"""The Alexa channel: the Echo Dot talks to the same agent, memory and thread as web chat.

Served by its own small app (`alexa_app`) on its own port (ALEXA_PORT), and that port is the only thing the tunnel
exposes. The main app (chat, /history, the memory page) is never reachable through it.

Rules (DECISIONS.md, 2026-12-07):
- Off unless ALEXA_ENABLED=1. Every request is signature-checked, must name ALEXA_SKILL_ID, and must come from an
  allow-listed Alexa userId. With no allow-list every turn is refused and the caller's id is logged, so he can
  copy his own id into ALEXA_ALLOWED_USER_IDS.
- No prompt change: the reply is the same text web chat would get, cleaned for speech in code.
- A lane-B reply (calendar, email, sensitive content) is never spoken, because spoken replies pass through Amazon;
  NOVA points him to the web chat instead.
- Alexa waits about 8 s. A progressive "On it." is sent at 2 s; past ALEXA_SOFT_DEADLINE_S the turn keeps running
  and its reply is held (in this process, for 10 minutes) until he asks "what did you find".
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request

from app.agent import handle_turn
from app import config
from app.deps import get_memory, get_store
from app.llm import LLM, get_lane_b_llm, get_llm
from app.store import Store
from channels.alexa_verify import VerificationError, verify_request
from channels.base import IncomingMessage
from memory.learn import MemoryKeeper

log = logging.getLogger("nova.alexa")

PROGRESS_AFTER_S = 2.0
HOLD_S = 600
FOLLOWUP = re.compile(r"\b(what did you find|any update|are you done|what('?s| is) the answer)\b", re.I)
LANE_B_SPOKEN = ("That answer has calendar or email details, and I don't read those out through Alexa. "
                 "It's in the web chat.")
NOT_SET_UP = "NOVA isn't set up for this Alexa account."

_learning: set = set()  # keep learning tasks referenced until they finish, as app/main.py does
_running: dict[str, asyncio.Task] = {}  # per Alexa user: a turn past the soft deadline, still going
_held: dict[str, tuple[float, str]] = {}  # per Alexa user: (expires_at, reply) once a deferred turn finishes


class AlexaChannel:
    name = "alexa"

    async def send(self, text: str) -> None:  # replies go back in the HTTP response
        pass


# ---------------------------------------------------------------- speech
def to_ssml(text: str) -> str:
    """Strip markdown and links so it reads naturally, then escape for SSML."""
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"[*_`#>]+", "", t)
    t = re.sub(r"^\s*(?:[-•]|\d+[.)])\s+", "", t, flags=re.M)
    t = re.sub(r"\s*\n+\s*", " ", t).strip()
    return f"<speak>{html.escape(t, quote=False)}</speak>"


def respond(text: str, end: bool = False, reprompt: str | None = None) -> dict:
    out: dict = {"outputSpeech": {"type": "SSML", "ssml": to_ssml(text)}, "shouldEndSession": end}
    if reprompt:
        out["reprompt"] = {"outputSpeech": {"type": "SSML", "ssml": to_ssml(reprompt)}}
    return {"version": "1.0", "response": out}


# ---------------------------------------------------------------- turns
def _reply_lane(store: Store, trace_id: str) -> str:
    row = store.conn.execute("SELECT lane FROM messages WHERE trace_id=? AND role='assistant' ORDER BY id DESC "
                             "LIMIT 1", (trace_id,)).fetchone()
    return (row[0] if row else None) or "A"


async def _run(text: str, llm: LLM, store: Store, memory: MemoryKeeper, lane_b: LLM) -> str:
    msg = IncomingMessage(channel=AlexaChannel.name, text=text,
                          received_at=datetime.now(ZoneInfo(config.get_settings().timezone)))
    r = await handle_turn(msg, llm, store, memory, lane_b)  # never raises: failures come back as a plain reply
    if r.memory_task:
        _learning.add(r.memory_task)
        r.memory_task.add_done_callback(_learning.discard)
    return LANE_B_SPOKEN if _reply_lane(store, r.trace_id) == "B" else r.reply


def _hold(user: str, task: asyncio.Task) -> None:
    _running[user] = task

    def done(t: asyncio.Task) -> None:
        _running.pop(user, None)
        ok = not t.cancelled() and t.exception() is None
        if not ok:
            log.warning("deferred Alexa turn did not finish (%s)", "cancelled" if t.cancelled() else
                        type(t.exception()).__name__)
        _held[user] = (time.time() + HOLD_S, t.result() if ok else "That one didn't work out, sorry.")

    task.add_done_callback(done)


def _take_held(user: str) -> str | None:
    item = _held.pop(user, None)
    return item[1] if item and item[0] > time.time() else None


async def _progressive(system: dict, request_id: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            await c.post(f"{system['apiEndpoint']}/v1/directives",
                         headers={"Authorization": f"Bearer {system['apiAccessToken']}"},
                         json={"header": {"requestId": request_id},
                               "directive": {"type": "VoicePlayer.Speak", "speech": "On it."}})
    except Exception as e:  # noqa: BLE001 - best effort; the real reply still comes
        log.info("progressive response skipped (%s)", type(e).__name__)


def _spoken_text(req: dict) -> str:
    intent = req.get("intent", {})
    name = intent.get("name", "")
    if name == "AMAZON.YesIntent":
        return "yes"
    if name == "AMAZON.NoIntent":
        return "no"
    slots = intent.get("slots") or {}
    return next((s.get("value") for s in slots.values() if s.get("value")), "") or ""


async def handle(payload: dict, llm: LLM, store: Store, memory: MemoryKeeper, lane_b: LLM) -> dict:
    req = payload.get("request", {})
    system = payload.get("context", {}).get("System", {})
    user = system.get("user", {}).get("userId", "")
    rtype = req.get("type")

    if rtype == "SessionEndedRequest":
        return {"version": "1.0", "response": {}}
    if rtype == "LaunchRequest":
        if held := _take_held(user):
            return respond(f"About what you asked earlier: {held}")
        return respond("Hey. What's up?", reprompt="I'm listening.")
    if rtype != "IntentRequest":
        return respond("I can't handle that one yet.", end=True)

    name = req.get("intent", {}).get("name", "")
    if name in ("AMAZON.StopIntent", "AMAZON.CancelIntent"):
        return respond("Later.", end=True)
    if name == "AMAZON.HelpIntent":
        return respond("Just talk to me, like you would in the chat.", reprompt="Go ahead.")
    text = _spoken_text(req).strip()
    if not text:
        return respond("Sorry, I didn't catch that.", reprompt="Say that again?")

    if FOLLOWUP.search(text):
        if held := _take_held(user):
            return respond(held)
        if user in _running:
            return respond("Still on it. Give me a few more seconds.")

    task = asyncio.create_task(_run(text, llm, store, memory, lane_b))
    done, _ = await asyncio.wait({task}, timeout=PROGRESS_AFTER_S)
    if not done:
        if system.get("apiEndpoint") and system.get("apiAccessToken") and req.get("requestId"):
            asyncio.create_task(_progressive(system, req["requestId"]))
        soft = config.get_settings().alexa_soft_deadline_s
        done, _ = await asyncio.wait({task}, timeout=max(0.1, soft - PROGRESS_AFTER_S))
    if not done:
        _hold(user, task)
        return respond("This one's taking a bit. Ask me what I found in a few seconds.",
                       reprompt="Ask me what I found when you're ready.")
    return respond(task.result())


# ---------------------------------------------------------------- the public app
def build_app(verify: bool = True) -> FastAPI:
    """Only POST /alexa. No docs, no OpenAPI, nothing else to find."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/alexa")
    async def alexa(request: Request, llm: LLM = Depends(get_llm), store: Store = Depends(get_store),
                    memory: MemoryKeeper = Depends(get_memory), lane_b: LLM = Depends(get_lane_b_llm)):
        s = config.get_settings()
        if not s.alexa_enabled:
            raise HTTPException(404, "Not Found")
        body = await request.body()
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as e:
            raise HTTPException(400, "Bad request.") from e
        if verify:
            try:
                await verify_request({k.lower(): v for k, v in request.headers.items()}, body,
                                     payload.get("request", {}).get("timestamp", ""))
            except VerificationError as e:
                log.warning("Alexa request refused: %s", e)  # the reason only, never the body
                raise HTTPException(400, "Bad request.") from e
        system = payload.get("context", {}).get("System", {})
        if not s.alexa_skill_id or system.get("application", {}).get("applicationId") != s.alexa_skill_id:
            raise HTTPException(400, "Bad request.")
        user = system.get("user", {}).get("userId", "")
        allowed = {u.strip() for u in s.alexa_allowed_user_ids.split(",") if u.strip()}
        if user not in allowed:
            log.warning("Alexa user not on ALEXA_ALLOWED_USER_IDS: %s", user)
            return respond(NOT_SET_UP, end=True)
        return await handle(payload, llm, store, memory, lane_b)

    return app


alexa_app = build_app()
