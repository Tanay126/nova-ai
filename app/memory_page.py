"""The "what do you know about me" page: list, reveal, edit, confirm, delete and undo memories.

Off unless NOVA_LOCAL_UI=1, and never on inside a container. When on, it only answers this machine:
- the client must be loopback and the Host header localhost/127.0.0.1/[::1] (blocks DNS rebinding);
- any proxy header (X-Forwarded-*, Forwarded, Via, X-Real-IP, ...) is refused, because behind a proxy
  every request arrives from loopback;
- an Origin header, if sent, must be local too;
- every API call needs the X-NOVA-UI header and a JSON body, so another site open in the browser can't
  trigger one (a cross-site form can't set either).

Sensitive text never appears in the list or the change log. It is sent only by /reveal, one memory at a
time, with Cache-Control: no-store. Nothing here logs memory text, and these routes put nothing on spans.
"""
import ipaddress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.config import local_ui_enabled
from app.deps import get_memory, get_store
from app.store import Store
from memory.learn import MemoryKeeper
from memory.store import PURGE_AFTER_DAYS, Memory, MemoryStore, MemoryStoreError

PAGE = Path(__file__).parent / "web" / "memory.html"
HELD_BACK = "held back from chat until routing is decided"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
PROXY_HEADERS = {"forwarded", "via", "x-real-ip", "x-client-ip", "x-cluster-client-ip", "true-client-ip",
                 "cf-connecting-ip", "fastly-client-ip", "x-original-forwarded-for"}
UI_HEADER = "x-nova-ui"
TYPE_ORDER = ["profile", "preference", "person", "commitment", "episode", "observation"]
LABEL_WORDS = 8
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
PAGE_HEADERS = NO_STORE | {
    "Content-Security-Policy": ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
    "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
}


def _hostname(value: str) -> str:
    return (urlsplit("//" + value).hostname or "").lower()


def _refusal(request: Request) -> str | None:
    """Why this request may not use the page, or None. The reason goes in a 403, never memory text."""
    for name in request.headers:
        if name.lower() in PROXY_HEADERS or name.lower().startswith("x-forwarded-"):
            return "Proxied requests are refused: the memory page only answers this machine directly."
    try:
        if not ipaddress.ip_address(request.client.host if request.client else "").is_loopback:
            return "Only this machine can use the memory page."
    except ValueError:
        return "Only this machine can use the memory page."
    if _hostname(request.headers.get("host", "")) not in LOCAL_HOSTS:
        return "Open the memory page at http://127.0.0.1 or http://localhost."
    origin = request.headers.get("origin")
    if origin is not None and _hostname(urlsplit(origin).netloc) not in LOCAL_HOSTS:
        return "Requests from other sites are refused."
    return None


def local_only(request: Request, response: Response) -> None:
    if not local_ui_enabled():
        raise HTTPException(404, "Not Found")
    if why := _refusal(request):
        raise HTTPException(403, why)
    response.headers.update(NO_STORE)


def from_this_page(request: Request) -> None:
    if request.headers.get(UI_HEADER) != "1":
        raise HTTPException(403, "Missing the X-NOVA-UI header.")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "Send a JSON body.")


router = APIRouter(dependencies=[Depends(local_only)], include_in_schema=False)
api = APIRouter(prefix="/memory/api", dependencies=[Depends(from_this_page)])


def get_mem(keeper: MemoryKeeper = Depends(get_memory)) -> MemoryStore:
    return keeper.store


class Empty(BaseModel):
    pass


class EditIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


class SensitiveIn(BaseModel):
    sensitive: bool
    confirm_gateway: bool = False  # he agreed his text will go to the gateway (only when turning it off)
    expect_derived: list[str] = []  # making it sensitive: the derived memories the preview showed
    include_derived: bool = False  # ...and he chose to make those sensitive too


class ForgetIn(BaseModel):
    expect: list[str]  # the ids the preview showed; refused if that set changed since


def _label(m: Memory) -> str:
    if m.sensitive:
        return "a private memory"
    if not m.content:
        return "(content wiped)"
    words = m.content.rstrip(".").split()
    return " ".join(words[:LABEL_WORDS]) + ("…" if len(words) > LABEL_WORDS else "")


def _view(m: Memory) -> dict:
    """A memory for the page. Sensitive text is never in here; /reveal is the only way to it."""
    return {
        "id": m.id, "type": m.type, "source": m.source, "confidence": m.confidence,
        "held_back": m.sensitive, "content": None if m.sensitive else m.content,
        "restriction": m.restriction, "due_at": m.due_at, "derived": bool(m.derived_from),
        "source_message_id": m.source_message_id, "created_at": m.created_at,
    }


def _fail(e: MemoryStoreError) -> HTTPException:
    return HTTPException(404 if str(e).startswith("No memory with id") else 409, str(e))


@router.get("/memory")
def page() -> FileResponse:
    return FileResponse(PAGE, headers=PAGE_HEADERS)


@api.post("/list")
def list_memories(_: Empty, mem: MemoryStore = Depends(get_mem)) -> dict:
    by_type: dict[str, list] = {t: [] for t in TYPE_ORDER}
    for m in mem.active(include_sensitive=True):
        by_type[m.type].append(_view(m))
    return {"held_back_label": HELD_BACK,
            "groups": [{"type": t, "memories": ms} for t, ms in by_type.items() if ms]}


@api.post("/memories/{mem_id}/reveal")
def reveal(mem_id: str, _: Empty, mem: MemoryStore = Depends(get_mem)) -> dict:
    """The one route that returns sensitive text: one memory, on click, never cached (no-store set above)."""
    try:
        m = mem.get(mem_id)
    except MemoryStoreError as e:
        raise _fail(e) from None
    if m.status != "active":
        raise HTTPException(409, "Only current memories can be revealed.")
    return {"id": m.id, "content": m.content}


@api.post("/memories/{mem_id}/edit")
def edit(mem_id: str, body: EditIn, mem: MemoryStore = Depends(get_mem)) -> dict:
    """A logged update by him. Source and confidence stay; a sensitive memory stays encrypted and unembedded."""
    try:
        old = mem.get(mem_id)
        new = mem.update(mem_id, body.content, source=old.source, actor="user", confidence=old.confidence)
    except MemoryStoreError as e:
        raise _fail(e) from None
    return _view(new)


@api.post("/memories/{mem_id}/confirm")
def confirm(mem_id: str, _: Empty, mem: MemoryStore = Depends(get_mem)) -> dict:
    try:
        return _view(mem.confirm(mem_id))
    except MemoryStoreError as e:
        raise _fail(e) from None


@api.post("/memories/{mem_id}/sensitive-preview")
def sensitive_preview(mem_id: str, _: Empty, mem: MemoryStore = Depends(get_mem)) -> dict:
    """Memories derived from this one that would stay non-sensitive unless he says otherwise. Changes nothing."""
    try:
        ids = mem.derived_not_sensitive(mem_id)
    except MemoryStoreError as e:
        raise _fail(e) from None
    return {"derived": [{"id": i, "label": _label(mem.get(i))} for i in ids]}


@api.post("/memories/{mem_id}/sensitive")
def set_sensitive(mem_id: str, body: SensitiveIn, mem: MemoryStore = Depends(get_mem),
                  chat: Store = Depends(get_store)) -> dict:
    """Making it sensitive also hides every message saved so far from future prompts, and changes derived
    memories only if he chose to (and only the ones he was shown)."""
    try:
        also = []
        if body.sensitive:
            derived = mem.derived_not_sensitive(mem_id)
            if sorted(derived) != sorted(body.expect_derived):
                raise HTTPException(409, "The memories derived from this one changed since you looked. "
                                         "Review it again.")
            also = derived if body.include_derived else []
        new = mem.set_sensitive(mem_id, body.sensitive, actor="user", confirm_gateway=body.confirm_gateway)
        for d in also:
            mem.set_sensitive(d, True, actor="user")
    except MemoryStoreError as e:
        raise _fail(e) from None
    hidden = chat.hide_all() if body.sensitive else 0
    return _view(new) | {"also_made_sensitive": also, "messages_hidden": hidden}


@api.post("/memories/{mem_id}/forget-preview")
def forget_preview(mem_id: str, _: Empty, mem: MemoryStore = Depends(get_mem)) -> dict:
    """What a delete would remove: this memory plus everything derived only from it. Changes nothing."""
    try:
        ids = mem.forget_preview(mem_id)
    except MemoryStoreError as e:
        raise _fail(e) from None
    return {"ids": ids, "items": [{"id": i, "label": _label(mem.get(i)), "held_back": mem.get(i).sensitive}
                                  for i in ids]}


@api.post("/memories/{mem_id}/forget")
def forget(mem_id: str, body: ForgetIn, mem: MemoryStore = Depends(get_mem), chat: Store = Depends(get_store)) -> dict:
    """Deletes, then hides the turns every removed memory (and its earlier versions) came from. Undo won't unhide."""
    try:
        if mem.forget_preview(mem_id) != body.expect:
            raise HTTPException(409, "What this would delete changed since you looked. Review it again.")
        deleted = mem.forget(mem_id, actor="user")
    except MemoryStoreError as e:
        raise _fail(e) from None
    chat.hide(chat.with_replies(mem.source_message_ids(deleted)))
    return {"deleted": deleted}


def _undo_problem(entry: dict, mem: MemoryStore, now: datetime) -> str | None:
    if entry["op"] not in ("add", "update", "delete"):
        return "Can't be undone."
    if entry["undone"]:
        return "Already undone."
    if entry["flag"]:
        return "Use the sensitive switch on the memory instead."
    if datetime.fromisoformat(entry["at"]) < now - timedelta(days=PURGE_AFTER_DAYS):
        return f"Older than {PURGE_AFTER_DAYS} days."
    return mem.undo_problem(entry["id"])


@api.post("/changes")
def changes(_: Empty, mem: MemoryStore = Depends(get_mem)) -> list[dict]:
    now = datetime.now(timezone.utc)
    out = []
    for e in mem.log(50):
        m = mem.get(e["memory_id"])
        problem = _undo_problem(e, mem, now)
        out.append({"id": e["id"], "at": e["at"], "op": e["op"], "flag": e["flag"], "actor": e["actor"],
                    "label": _label(m), "held_back": m.sensitive, "undoable": problem is None, "why_not": problem})
    return out


@api.post("/changes/{log_id}/undo")
def undo(log_id: int, _: Empty, mem: MemoryStore = Depends(get_mem)) -> dict:
    if (entry := mem.log_entry(log_id)) is None:
        raise HTTPException(404, f"No change with id {log_id}.")
    if problem := _undo_problem(entry, mem, datetime.now(timezone.utc)):
        raise HTTPException(409, problem)
    try:
        mem.undo(log_id, actor="user")
    except MemoryStoreError as e:
        raise _fail(e) from None
    return {"undone": log_id}


router.include_router(api)
