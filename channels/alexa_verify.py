"""Checks that a request really comes from Alexa. Required for a self-hosted skill endpoint.

Cert URL shape, cert chain to a trusted root with SAN echo-api.amazon.com, RSA-SHA256 signature over the raw
body, and a request timestamp within 150 seconds. Any failure raises VerificationError; nothing is processed.
"""
from __future__ import annotations

import base64
import posixpath
import time
from datetime import UTC, datetime
from urllib.parse import urlparse

import certifi
import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.x509.verification import PolicyBuilder, Store

ALEXA_SAN = "echo-api.amazon.com"
MAX_SKEW_S = 150
_cache: dict[str, tuple[float, x509.Certificate]] = {}
_store: Store | None = None


class VerificationError(Exception):
    pass


def check_cert_url(url: str) -> None:
    u = urlparse(url)
    if u.scheme.lower() != "https":
        raise VerificationError("cert url scheme")
    if (u.hostname or "").lower() != "s3.amazonaws.com":
        raise VerificationError("cert url host")
    if not posixpath.normpath(u.path or "/").startswith("/echo.api/"):
        raise VerificationError("cert url path")
    if u.port not in (None, 443):
        raise VerificationError("cert url port")


def check_timestamp(ts: str, now: datetime | None = None) -> None:
    try:
        when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError) as e:
        raise VerificationError("bad timestamp") from e
    if abs(((now or datetime.now(UTC)) - when).total_seconds()) > MAX_SKEW_S:
        raise VerificationError("stale request")


def _trust_store() -> Store:
    global _store
    if _store is None:
        with open(certifi.where(), "rb") as f:
            _store = Store(x509.load_pem_x509_certificates(f.read()))
    return _store


async def _signing_cert(url: str) -> x509.Certificate:
    hit = _cache.get(url)
    if hit and hit[0] > time.time():
        return hit[1]
    async with httpx.AsyncClient(timeout=3) as c:
        r = await c.get(url)
    r.raise_for_status()
    chain = x509.load_pem_x509_certificates(r.content)
    verifier = PolicyBuilder().store(_trust_store()).build_server_verifier(x509.DNSName(ALEXA_SAN))
    try:
        verifier.verify(chain[0], chain[1:])  # validity dates, chain to a trusted root, and the SAN
    except Exception as e:
        raise VerificationError(f"untrusted cert: {type(e).__name__}") from e
    _cache[url] = (min(time.time() + 3600, chain[0].not_valid_after_utc.timestamp()), chain[0])
    return chain[0]


async def verify_request(headers: dict[str, str], body: bytes, timestamp: str) -> None:
    url, sig = headers.get("signaturecertchainurl"), headers.get("signature-256")
    if not url or not sig:
        raise VerificationError("missing signature headers")
    check_cert_url(url)
    check_timestamp(timestamp)
    cert = await _signing_cert(url)
    try:
        cert.public_key().verify(base64.b64decode(sig), body, padding.PKCS1v15(), hashes.SHA256())
    except Exception as e:
        raise VerificationError("bad signature") from e
