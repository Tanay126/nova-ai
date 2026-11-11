"""Calendar, mail and web search sources behind small interfaces (sub-step 3.6, plan section 3).

Only fakes exist in Phase 3 before real accounts: each reads a synthetic YAML fixture named by CALENDAR_SOURCE,
MAIL_SOURCE or SEARCH_SOURCE ("fake:<path.yaml>"), with an optional "#<failure>" that makes every call fail the way a
real service can (plan section 11): timeout, auth, ratelimit (Retry-After 30 s), ratelimit_short (Retry-After 1 s,
once), empty, partial. Real connectors (3.9 onward) implement the same methods. Sources return plain data; the tools
turn it into wrapped, URL-stripped text.
"""
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import yaml

FAILURES = ("timeout", "auth", "ratelimit", "ratelimit_short", "empty", "partial")


class SourceError(Exception):
    """A source failed. Subclasses say how; the tool turns each into one fixed readable line."""


class SourceTimeout(SourceError):
    pass


class SourceAuthExpired(SourceError):
    pass


class SourceRateLimited(SourceError):
    def __init__(self, retry_after_s: float):
        super().__init__(f"rate limited, retry after {retry_after_s:g}s")
        self.retry_after_s = retry_after_s


class SourcePartial(SourceError):
    """A page of results failed: treated as a failure, never a partial answer."""


class SourceNotConfigured(SourceError):
    pass


@dataclass(frozen=True)
class Event:
    id: str
    title: str
    start: datetime
    end: datetime
    all_day: bool = False
    cancelled: bool = False
    location: str = ""
    description: str = ""


@dataclass(frozen=True)
class MailHeader:
    id: str
    sender: str
    subject: str
    date: datetime


@dataclass(frozen=True)
class SearchResult:
    title: str
    site: str
    snippet: str


class CalendarSource(Protocol):
    async def events(self, start: date, end: date) -> list[Event]: ...


class MailSource(Protocol):
    async def headers(self, since: date) -> list[MailHeader]: ...

    async def body(self, message_id: str) -> str | None: ...


class SearchSource(Protocol):
    async def search(self, query: str) -> list[SearchResult]: ...


def parse_spec(spec: str) -> tuple[Path, str]:
    """"fake:path.yaml#failure" -> (path, failure or "")."""
    if not spec.startswith("fake:"):
        raise SourceNotConfigured("not connected")
    path, _, failure = spec[len("fake:"):].partition("#")
    if failure and failure not in FAILURES:
        raise SourceNotConfigured(f"unknown failure mode {failure!r}")
    return Path(path), failure


@lru_cache(maxsize=16)
def _fixture(path: str, mtime: float) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}


def load_fixture(path: Path) -> dict:
    try:
        return _fixture(str(path), path.stat().st_mtime)
    except (OSError, yaml.YAMLError) as e:
        raise SourceNotConfigured(f"fixture unreadable ({type(e).__name__})") from e


def _dt(value) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


class _Fake:
    def __init__(self, spec: str):
        self.path, self.failure = parse_spec(spec)
        self.data = load_fixture(self.path)
        self.calls = 0

    def _fail(self) -> bool:
        """Raise the configured failure; True means "succeed with nothing" (empty)."""
        self.calls += 1
        if self.failure == "timeout":
            raise SourceTimeout("timed out")
        if self.failure == "auth":
            raise SourceAuthExpired("invalid_grant")
        if self.failure == "ratelimit":
            raise SourceRateLimited(30)
        if self.failure == "ratelimit_short" and self.calls == 1:
            raise SourceRateLimited(1)
        if self.failure == "partial":
            raise SourcePartial("page 2 failed")
        return self.failure == "empty"


class FakeCalendarSource(_Fake):
    async def events(self, start: date, end: date) -> list[Event]:
        if self._fail():
            return []
        out = []
        for e in self.data.get("events") or []:
            ev = Event(id=str(e["id"]), title=str(e["title"]), start=_dt(e["start"]), end=_dt(e["end"]),
                       all_day=bool(e.get("all_day")), cancelled=e.get("status") == "cancelled",
                       location=str(e.get("location") or ""), description=str(e.get("description") or ""))
            if ev.start.date() <= end and ev.end.date() >= start:
                out.append(ev)
        return sorted(out, key=lambda ev: (ev.start, ev.title))


class FakeMailSource(_Fake):
    async def headers(self, since: date) -> list[MailHeader]:
        if self._fail():
            return []
        out = [MailHeader(str(m["id"]), str(m["from"]), str(m["subject"]), _dt(m["date"]))
               for m in self.data.get("messages") or []]
        return sorted((h for h in out if h.date.date() >= since), key=lambda h: h.date, reverse=True)

    async def body(self, message_id: str) -> str | None:
        if self._fail():
            return None
        for m in self.data.get("messages") or []:
            if str(m["id"]) == message_id:
                return str(m.get("body") or "")
        return None


class FakeSearchSource(_Fake):
    async def search(self, query: str) -> list[SearchResult]:
        if self._fail():
            return []
        return [SearchResult(str(r["title"]), str(r["site"]), str(r["snippet"]))
                for r in self.data.get("results") or []]


def _setting(name: str) -> str:
    from app.config import get_settings
    return getattr(get_settings(), name)


def configured(name: str) -> bool:
    return bool(_setting(name))


def calendar_source() -> FakeCalendarSource:
    return FakeCalendarSource(_setting("calendar_source"))


def mail_source() -> FakeMailSource:
    return FakeMailSource(_setting("mail_source"))


def search_source() -> FakeSearchSource:
    return FakeSearchSource(_setting("search_source"))
