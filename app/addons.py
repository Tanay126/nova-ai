"""Which ASU gateway add-ons ("boons") are active on the models NOVA uses, checked once at startup.

The gateway can give a model its own tools (web search, image generation, vision) that run inside the gateway. NOVA
sends `x-obleth-boons: off` on every request (app/llm.py). This check reads each configured model's add-ons from
GET /v1/models, logs a warning naming any model with one active, and lets /health fail if a chat-type model has
web_search active while that header isn't being sent. Only model IDs and add-on names are read or logged.
"""
import logging
from dataclasses import dataclass, field

import httpx

from app.config import Settings
from app.llm import ADDONS_HEADER, ADDONS_OFF, gateway_headers

log = logging.getLogger("nova.addons")
CHECK_TIMEOUT_S = 5.0


@dataclass
class AddonStatus:
    checked: bool = False
    error: str = ""  # why the check couldn't run; never a key or content
    active: dict[str, list[str]] = field(default_factory=dict)  # model id -> active add-on names
    chat_models: list[str] = field(default_factory=list)  # chat-type models: primary, fallback, background, judge


STATUS = AddonStatus()  # filled at startup; read by /health


def chat_models(s: Settings) -> list[str]:
    """Every chat-type model NOVA or its evals send text to, including the eval judge (it reads whole transcripts)."""
    return [m for m in dict.fromkeys([s.llm_primary_model, s.llm_fallback_model, s.llm_background_model,
                                      s.llm_judge_model]) if m]


def sends_addons_off() -> bool:
    """True if every gateway request carries the add-ons-off header (it's built in one place)."""
    return gateway_headers("k").get(ADDONS_HEADER) == ADDONS_OFF


async def check(s: Settings, transport: httpx.AsyncBaseTransport | None = None) -> AddonStatus:
    """Read active add-ons for the configured models. Never raises: a failed check is reported, not fatal."""
    models = chat_models(s) + ([s.llm_embedding_model] if s.llm_embedding_model else [])
    status = AddonStatus(chat_models=chat_models(s))
    base = s.llm_primary_base_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=CHECK_TIMEOUT_S, transport=transport) as client:
            r = await client.get(f"{base}/models", headers=gateway_headers(s.llm_primary_api_key.get_secret_value()))
        r.raise_for_status()
        listed = {m.get("id"): m for m in r.json().get("data") or []}
    except (httpx.HTTPError, ValueError) as e:
        status.error = f"couldn't read /models: {type(e).__name__}"
        log.warning("Gateway add-on check failed (%s); /health reports it as unchecked.", status.error)
        return status
    status.checked = True
    for model in models:
        boons = (listed.get(model) or {}).get("boon_details") or {}
        names = sorted(n for n, d in boons.items() if isinstance(d, dict) and d.get("active"))
        if names:
            status.active[model] = names
            log.warning("Gateway add-ons active on %s: %s. NOVA sends %s: %s on every request.",
                        model, ", ".join(names), ADDONS_HEADER, ADDONS_OFF if sends_addons_off() else "(MISSING)")
    return status


def health(status: AddonStatus | None = None) -> tuple[bool, dict]:
    """(ok, details) for /health. Fails only when a chat-type model has web_search and the header isn't sent."""
    st = status or STATUS
    header = sends_addons_off()
    exposed = [m for m in st.chat_models if "web_search" in st.active.get(m, [])]
    details = {"checked": st.checked, "header_off_sent": header, "active": st.active}
    if st.error:
        details["error"] = st.error
    if exposed and not header:
        details["problem"] = f"web_search add-on active on {', '.join(exposed)} and {ADDONS_HEADER}: off isn't sent"
        return False, details
    return True, details
