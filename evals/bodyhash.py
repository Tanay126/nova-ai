"""Hash every chat request body an eval sends, to compare arms (e.g. NOVA_TOOLS=0 vs 1) on live runs.

The only thing masked is the timestamp on the system prompt's "Right now" clock line (it moves between runs);
the day, date and time are replaced, the "Right now: " label and the "(timezone)" after it are kept, and
nothing else in the body is touched. A body without exactly one clock timestamp is hashed unmasked.

This is a sanity check on live runs. The golden-file tests (frozen clock) remain the proof of byte-identity.
"""
import hashlib
import re

import httpx

# "Right now: Monday 2 November 2026, 9:05 AM (America/Phoenix)" (app/context.py format_now), as it appears
# inside the JSON-encoded request body.
CLOCK = re.compile(rb"(Right now: )[A-Z][a-z]+day \d{1,2} [A-Z][a-z]+ \d{4}, \d{1,2}:\d{2} [AP]M( \()")
MASK = b"<CLOCK>"


def mask_clock(body: bytes) -> bytes:
    """Replace only the clock timestamp; anything else that differs still differs after masking."""
    if len(CLOCK.findall(body)) != 1:
        return body
    return CLOCK.sub(rb"\1" + MASK + rb"\2", body)


def digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


class HashingTransport(httpx.AsyncBaseTransport):
    """Passes requests through to the network unchanged and keeps every request body exactly as sent."""

    def __init__(self):
        self._inner = httpx.AsyncHTTPTransport()
        self.bodies: list[bytes] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(bytes(request.content))
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        pass  # each AsyncClient closes its transport; keep ours open for the whole eval run

    async def close_for_real(self) -> None:
        await self._inner.aclose()
