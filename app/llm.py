"""The one place NOVA talks to a language model.

Nothing else in the codebase imports a model SDK, so the provider can change
without a rewrite. Primary: a model on the ASU gateway (any OpenAI-compatible
API). When it fails: a second gateway model, then local Ollama.
"""
import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from app import deadline
from app.config import get_settings, thinking_off_problem


# ASU gateway add-ons ("boons": web search, image generation, vision) run tools inside the gateway, and a
# gateway-run web search writes its own query from a prompt that may hold memories. NOVA turns every add-on off on
# every gateway request (chat, fallback, extractor, judge, embeddings). See docs.rc.asu.edu/ai/api/chat.
ADDONS_HEADER = "x-obleth-boons"  # request: "off" disables add-ons; response: the add-ons that acted (metadata only)
ADDONS_OFF = "off"


def gateway_headers(api_key: str) -> dict:
    """Headers for every gateway request. /health checks that the add-ons-off header is in here."""
    return {"Authorization": f"Bearer {api_key}", ADDONS_HEADER: ADDONS_OFF}


class LLMError(RuntimeError):
    """A model call failed. The message is safe to show in logs and the UI.

    `kind` says what failed, so the reply to him can say it without guessing: "busy" (timeout, 503, 429),
    "unreachable" (connection, auth, unknown model, other HTTP errors), "deadline" (the turn ran out of time)."""

    def __init__(self, message: str, kind: str = "unreachable"):
        super().__init__(message)
        self.kind = kind


class DeadlineExceeded(LLMError):
    """The turn's deadline passed; no further call is made this turn."""

    def __init__(self, message: str):
        super().__init__(message, kind="deadline")


class LaneBUnavailable(LLMError):
    """The lane-B route failed or doesn't exist. Lane-B content never falls back to another model: the turn fails
    closed with a plain line (plan section 4, degraded mode)."""

    def __init__(self, message: str):
        super().__init__(message, kind="lane_b")


def transport_error(e: Exception, who: str, timeout: float) -> LLMError:
    """Every failure below an HTTP status, as one readable LLMError: a timeout (incl. PoolTimeout) is "busy"; a
    refused connection, a dropped read or write, a protocol error or anything else is "unreachable". Never raw."""
    if isinstance(e, httpx.TimeoutException):
        return LLMError(f"{who} took longer than {timeout:.0f}s to answer.", kind="busy")
    if isinstance(e, httpx.ConnectError):
        return LLMError(f"Can't reach {who}.")
    return LLMError(f"The connection to {who} failed ({type(e).__name__}).")


def _json(r: httpx.Response, who: str) -> dict:
    try:
        data = r.json()
    except ValueError as e:
        raise LLMError(f"{who} sent a reply that isn't JSON.") from e
    if not isinstance(data, dict):
        raise LLMError(f"{who} sent an unexpected reply.")
    return data


MAX_RETRIES = 2  # retries of a 503/429 that sends Retry-After, with backoff, inside the turn deadline
MAX_RETRY_WAIT_S = 10.0  # never wait longer than this for one retry
RATE_LIMIT_MAX_WAIT_S = 2.0  # a 429 is retried only if Retry-After is this short (Phase 3 plan, section 11)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMReply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    provider: str = ""
    model: str = ""  # the model that actually answered (after any fallback)
    addons: str = ""  # gateway's x-obleth-boons response header: add-ons that acted on the request; never content


class LLM(Protocol):
    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply: ...


class Embedder(Protocol):
    model: str  # stored with every vector, so vectors from different models are never compared

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class OllamaLLM:
    provider = "ollama"

    def __init__(self, base_url: str, model: str, timeout_s: float = 60.0,
                 transport: httpx.AsyncBaseTransport | None = None,
                 options: dict | None = None, format: str | None = None, interactive: bool = False,
                 think: bool | None = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.interactive = interactive  # a chat-turn call: capped by the turn deadline
        self.options = options  # e.g. {"temperature": 0} for the eval judge
        self.format = format  # "json" forces a JSON reply
        self._transport = transport  # tests inject a mock transport
        # Models that think by default (qwen3) run with thinking off, like qwen35- on the gateway (2026-10-28):
        # thinking makes a one-line reply many times slower. None leaves Ollama's default (no "think" field sent).
        self.think = think if think is not None else (False if model.startswith(OLLAMA_THINKS) else None)

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        payload: dict = {"model": self.model, "messages": _ollama_messages(messages), "stream": False}
        if self.think is not None:
            payload["think"] = self.think
        if tools:
            payload["tools"] = tools
        if self.options:
            payload["options"] = self.options
        if self.format:
            payload["format"] = self.format
        timeout = deadline.call_timeout(self.timeout_s) if self.interactive else self.timeout_s
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
                r = await client.post(f"{self.base_url}/api/chat", json=payload)
        except httpx.ConnectError as e:
            raise LLMError(f"Can't reach Ollama at {self.base_url}. Is `ollama serve` running?") from e
        except httpx.HTTPError as e:  # timeouts, dropped connections, protocol errors: never raw
            raise transport_error(e, "Ollama", timeout) from e

        if r.status_code == 404 and "not found" in r.text:
            raise LLMError(f"Model '{self.model}' isn't installed. Run `ollama pull {self.model}`.")
        if r.status_code != 200:
            raise LLMError(f"Ollama returned HTTP {r.status_code}: {r.text[:200]}")

        data = _json(r, "Ollama")
        try:
            msg = data.get("message") or {}
            calls = [
                ToolCall(id=f"call_{i}", name=c["function"]["name"], arguments=c["function"].get("arguments") or {})
                for i, c in enumerate(msg.get("tool_calls") or [])
            ]
        except (KeyError, TypeError, AttributeError) as e:
            raise LLMError("Ollama sent a reply in an unexpected shape.") from e
        return LLMReply(
            text=(msg.get("content") or "").strip(),
            tool_calls=calls,
            input_tokens=data.get("prompt_eval_count", 0),
            output_tokens=data.get("eval_count", 0),
            provider=self.provider,
            model=self.model,
        )


OLLAMA_THINKS = ("qwen3:", "qwen3-")  # Ollama models that think unless told not to


def _ollama_messages(messages: list[dict]) -> list[dict]:
    """Ollama's /api/chat wants tool-call arguments as an object; the tool loop keeps them as a JSON string (the
    OpenAI shape). Only those arguments are converted; every other message is passed through unchanged."""
    out = []
    for m in messages:
        calls = m.get("tool_calls")
        if not calls:
            out.append(m)
            continue
        fixed = []
        for c in calls:
            fn = dict(c.get("function") or {})
            if isinstance(fn.get("arguments"), str):
                try:
                    fn["arguments"] = json.loads(fn["arguments"] or "{}")
                except ValueError:
                    fn["arguments"] = {}
            fixed.append({**c, "function": fn})
        out.append({**m, "tool_calls": fixed})
    return out


class OpenAICompatLLM:
    """Any /v1/chat/completions API. Used for the ASU Research Computing gateway."""

    def __init__(self, base_url: str, api_key: str, model: str, timeout_s: float = 60.0,
                 transport: httpx.AsyncBaseTransport | None = None,
                 options: dict | None = None, format: str | None = None, provider: str = "asu",
                 interactive: bool = False):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.interactive = interactive  # a chat-turn call: capped by the turn deadline
        self.options = options  # same meaning as OllamaLLM: {"temperature": 0}
        self.format = format
        self.provider = provider
        self._api_key = api_key  # never logged or put in error messages
        self._transport = transport

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        payload: dict = {"model": self.model, "messages": messages, **(self.options or {})}
        if tools:
            payload["tools"] = tools
        if self.format == "json":
            payload["response_format"] = {"type": "json_object"}
        data, addons = await _gateway_post(self, "/chat/completions", payload)
        try:
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            calls = []
            for i, c in enumerate(msg.get("tool_calls") or []):
                args = c["function"].get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except json.JSONDecodeError:
                        args = {"_unparsed": args}  # surfaced to the tool layer as a readable error later
                calls.append(ToolCall(id=c.get("id") or f"call_{i}", name=c["function"]["name"], arguments=args))
            usage = data.get("usage") or {}
            text = re.sub(r"<think>.*?</think>", "", msg.get("content") or "", flags=re.S)  # reasoning models
        except (KeyError, TypeError, AttributeError, IndexError) as e:
            raise LLMError(f"The {self.provider} gateway sent a reply in an unexpected shape.") from e
        return LLMReply(
            text=text.strip(),
            tool_calls=calls,
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
            provider=self.provider,
            model=self.model,
            addons=addons,
        )


class OpenAICompatEmbedder:
    """Any /v1/embeddings API. Recall never passes it sensitive memories (see memory/recall.py)."""

    def __init__(self, base_url: str, api_key: str, model: str, timeout_s: float = 60.0,
                 transport: httpx.AsyncBaseTransport | None = None, provider: str = "asu",
                 interactive: bool = False):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.interactive = interactive  # recall's query embedding runs inside the turn deadline
        self.provider = provider
        self._api_key = api_key  # never logged or put in error messages
        self._transport = transport

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        data, _ = await _gateway_post(self, "/embeddings", {"model": self.model, "input": texts})
        try:
            rows = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
            if len(rows) != len(texts):
                raise LLMError(f"The {self.provider} gateway returned {len(rows)} embeddings for {len(texts)} texts.")
            return [row["embedding"] for row in rows]
        except (KeyError, TypeError, AttributeError) as e:
            raise LLMError(f"The {self.provider} gateway sent embeddings in an unexpected shape.") from e


async def _gateway_post(client_of: OpenAICompatLLM | OpenAICompatEmbedder, path: str,
                        payload: dict) -> tuple[dict, str]:
    """POST to an OpenAI-compatible gateway, with add-ons off, and turn every failure into a readable LLMError.

    Returns the JSON body and the add-ons the gateway reports acting on the request ("" if none reported).
    """
    c = client_of
    headers = gateway_headers(c._api_key)  # add-ons off on every attempt, retries included
    interactive = getattr(c, "interactive", False)
    for attempt in range(MAX_RETRIES + 1):
        timeout = deadline.call_timeout(c.timeout_s) if interactive else c.timeout_s
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=c._transport) as client:
                r = await client.post(f"{c.base_url}{path}", json=payload, headers=headers)
        except httpx.ConnectError as e:
            raise LLMError(f"Can't reach the {c.provider} gateway at {c.base_url}.") from e
        except httpx.HTTPError as e:  # timeouts (incl. pool), dropped reads/writes, protocol errors: never raw
            raise transport_error(e, f"The {c.provider} gateway", timeout) from e
        wait = _retry_wait(r, attempt)
        if wait is None or attempt == MAX_RETRIES:
            break
        remaining = deadline.left() if interactive else None
        if remaining is not None and wait + deadline.MIN_CALL_S >= remaining:
            break  # no time to wait and try again inside the turn
        await (deadline.sleep(wait) if interactive else asyncio.sleep(wait))

    if r.status_code in (401, 403):
        raise LLMError(f"The {c.provider} gateway rejected the API key (HTTP {r.status_code}).")
    if r.status_code == 404:
        raise LLMError(f"Model '{c.model}' isn't on the {c.provider} gateway. Check GET /models.")
    if r.status_code == 429:
        raise LLMError(f"The {c.provider} gateway is rate-limiting us. Try again shortly.", kind="busy")
    if r.status_code == 503:
        raise LLMError(f"The {c.provider} gateway is busy (HTTP 503).", kind="busy")
    if r.status_code != 200:
        raise LLMError(f"The {c.provider} gateway returned HTTP {r.status_code}: {r.text[:200]}")
    return _json(r, f"The {c.provider} gateway"), r.headers.get(ADDONS_HEADER, "")


def _retry_wait(r: httpx.Response, attempt: int) -> float | None:
    """Seconds to wait before retrying this response, or None if it shouldn't be retried. Only a 503, or a 429
    with a short Retry-After, that sends Retry-After is retried; the wait doubles each time."""
    if r.status_code not in (429, 503):
        return None
    try:
        after = float(r.headers.get("retry-after", ""))
    except ValueError:
        return None
    if after < 0 or (r.status_code == 429 and after > RATE_LIMIT_MAX_WAIT_S):
        return None
    return min(after * (2 ** attempt), MAX_RETRY_WAIT_S)


class FallbackLLM:
    """Try each model in order until one answers. The reply's provider and model say which."""

    def __init__(self, *chain: LLM):
        self.chain = chain
        self.model = getattr(chain[0], "model", "?")

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        errors: list[LLMError] = []
        for llm in self.chain:
            try:
                return await llm.chat(messages, tools)
            except DeadlineExceeded:
                raise  # out of time: no further model is tried this turn
            except LLMError as e:
                errors.append(e)
        raise combined(errors)


def combined(errors: list[LLMError]) -> LLMError:
    """One error for a chain where every model failed: "busy" if they all were, else "unreachable"."""
    kind = "busy" if errors and all(e.kind == "busy" for e in errors) else "unreachable"
    return LLMError(" Then: ".join(str(e) for e in errors), kind=kind)


def build_llm(model: str | None = None, *, background: bool = False, fallback: bool = True,
              options: dict | None = None, format: str | None = None,
              transport: httpx.AsyncBaseTransport | None = None) -> LLM:
    """The configured model. `model` overrides the ID; `background` picks LLM_BACKGROUND_MODEL.

    `transport` lets the memory evals record every request body actually sent.
    """
    s = get_settings()
    interactive = not background  # chat-turn models: 20 s per call, capped by the turn deadline
    timeout = s.chat_timeout_s if interactive else s.llm_timeout_s
    local = OllamaLLM(s.ollama_base_url, s.ollama_model, timeout, options=options, format=format,
                      transport=transport, interactive=interactive)
    if s.llm_provider == "ollama":
        return local
    if s.llm_provider == "asu":
        model = model or (background and s.llm_background_model) or s.llm_primary_model
        extra = s.llm_primary_extra if model == s.llm_primary_model else {}
        if problem := thinking_off_problem(model, extra):
            raise LLMError(problem)
        primary = OpenAICompatLLM(s.llm_primary_base_url, s.llm_primary_api_key.get_secret_value(), model, timeout,
                                  options={**extra, **(options or {})} or None, format=format,
                                  transport=transport, interactive=interactive)
        if not fallback:
            return primary
        chain: list[LLM] = [primary]
        if s.llm_fallback_model and s.llm_fallback_model != model:
            chain.append(OpenAICompatLLM(s.llm_fallback_base_url or s.llm_primary_base_url,
                                         (s.llm_fallback_api_key or s.llm_primary_api_key).get_secret_value(),
                                         s.llm_fallback_model, timeout, options=options, format=format,
                                         transport=transport, interactive=interactive))
        if s.llm_local_fallback == "ollama":
            chain.append(local)
        return FallbackLLM(*chain) if len(chain) > 1 else primary
    raise LLMError(f"Provider '{s.llm_provider}' isn't implemented yet.")


def build_embedder(transport: httpx.AsyncBaseTransport | None = None) -> Embedder | None:
    """The configured embedding model, or None (recall then ranks by entity and recency only).

    No fallback model: vectors from two models can't be compared, so a failure just skips vectors for a turn.
    """
    s = get_settings()
    if s.llm_provider != "asu" or not s.llm_embedding_model:
        return None
    return OpenAICompatEmbedder(s.llm_primary_base_url, s.llm_primary_api_key.get_secret_value(),
                                s.llm_embedding_model, s.llm_timeout_s, transport=transport, interactive=True)


class UnavailableLLM:
    """A lane-B route that can't be used (LANE_B_PROVIDER=paid before its adapter exists). Every call fails closed."""
    provider = "none"

    def __init__(self, model: str, reason: str):
        self.model, self.reason = model, reason

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        raise LaneBUnavailable(self.reason)


def build_lane_b_llm(transport: httpx.AsyncBaseTransport | None = None) -> LLM:
    """The lane-B route (plan section 8; LANE_B_PROVIDER, default local). One model, never a chain: lane-B content
    must not fall back to another provider, so if this fails the turn fails closed.

    - local: Ollama on this machine (OLLAMA_MODEL).
    - asu: the gateway's primary model, with the add-ons-off header (config allows it only with Tanay's dated
      risk-acceptance row in DECISIONS.md).
    - paid: no adapter yet (due 2027-03-31), so every lane-B call fails closed.
    """
    s = get_settings()
    if s.lane_b_provider == "local":
        return OllamaLLM(s.ollama_base_url, s.ollama_model, s.chat_timeout_s, transport=transport, interactive=True)
    if s.lane_b_provider == "asu":
        extra = s.llm_primary_extra
        if problem := thinking_off_problem(s.llm_primary_model, extra):
            raise LLMError(problem)
        return OpenAICompatLLM(s.llm_primary_base_url, s.llm_primary_api_key.get_secret_value(), s.llm_primary_model,
                               s.chat_timeout_s, options=extra or None, transport=transport, interactive=True)
    return UnavailableLLM("paid", "The paid lane-B provider has no adapter yet.")


def get_llm() -> LLM:
    return build_llm()


def get_lane_b_llm() -> LLM:
    return build_lane_b_llm()
