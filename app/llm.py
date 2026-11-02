"""The one place NOVA talks to a language model.

Nothing else in the codebase imports a model SDK, so the provider can change
without a rewrite. Primary: a model on the ASU gateway (any OpenAI-compatible
API). When it fails: a second gateway model, then local Ollama.
"""
import json
import re
from dataclasses import dataclass, field
from typing import Protocol

import httpx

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
    """A model call failed. The message is safe to show in logs and the UI."""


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
                 options: dict | None = None, format: str | None = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.options = options  # e.g. {"temperature": 0} for the eval judge
        self.format = format  # "json" forces a JSON reply
        self._transport = transport  # tests inject a mock transport

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        payload: dict = {"model": self.model, "messages": messages, "stream": False}
        if tools:
            payload["tools"] = tools
        if self.options:
            payload["options"] = self.options
        if self.format:
            payload["format"] = self.format
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, transport=self._transport) as client:
                r = await client.post(f"{self.base_url}/api/chat", json=payload)
        except httpx.ConnectError as e:
            raise LLMError(f"Can't reach Ollama at {self.base_url}. Is `ollama serve` running?") from e
        except httpx.TimeoutException as e:
            raise LLMError(f"Ollama took longer than {self.timeout_s:.0f}s to answer.") from e

        if r.status_code == 404 and "not found" in r.text:
            raise LLMError(f"Model '{self.model}' isn't installed. Run `ollama pull {self.model}`.")
        if r.status_code != 200:
            raise LLMError(f"Ollama returned HTTP {r.status_code}: {r.text[:200]}")

        data = r.json()
        msg = data.get("message") or {}
        calls = [
            ToolCall(id=f"call_{i}", name=c["function"]["name"], arguments=c["function"].get("arguments") or {})
            for i, c in enumerate(msg.get("tool_calls") or [])
        ]
        return LLMReply(
            text=(msg.get("content") or "").strip(),
            tool_calls=calls,
            input_tokens=data.get("prompt_eval_count", 0),
            output_tokens=data.get("eval_count", 0),
            provider=self.provider,
            model=self.model,
        )


class OpenAICompatLLM:
    """Any /v1/chat/completions API. Used for the ASU Research Computing gateway."""

    def __init__(self, base_url: str, api_key: str, model: str, timeout_s: float = 60.0,
                 transport: httpx.AsyncBaseTransport | None = None,
                 options: dict | None = None, format: str | None = None, provider: str = "asu"):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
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
                 transport: httpx.AsyncBaseTransport | None = None, provider: str = "asu"):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.provider = provider
        self._api_key = api_key  # never logged or put in error messages
        self._transport = transport

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        data, _ = await _gateway_post(self, "/embeddings", {"model": self.model, "input": texts})
        rows = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
        if len(rows) != len(texts):
            raise LLMError(f"The {self.provider} gateway returned {len(rows)} embeddings for {len(texts)} texts.")
        return [row["embedding"] for row in rows]


async def _gateway_post(client_of: OpenAICompatLLM | OpenAICompatEmbedder, path: str,
                        payload: dict) -> tuple[dict, str]:
    """POST to an OpenAI-compatible gateway, with add-ons off, and turn every failure into a readable LLMError.

    Returns the JSON body and the add-ons the gateway reports acting on the request ("" if none reported).
    """
    c = client_of
    headers = gateway_headers(c._api_key)
    try:
        async with httpx.AsyncClient(timeout=c.timeout_s, transport=c._transport) as client:
            r = await client.post(f"{c.base_url}{path}", json=payload, headers=headers)
    except httpx.ConnectError as e:
        raise LLMError(f"Can't reach the {c.provider} gateway at {c.base_url}.") from e
    except httpx.TimeoutException as e:
        raise LLMError(f"The {c.provider} gateway took longer than {c.timeout_s:.0f}s to answer.") from e

    if r.status_code in (401, 403):
        raise LLMError(f"The {c.provider} gateway rejected the API key (HTTP {r.status_code}).")
    if r.status_code == 404:
        raise LLMError(f"Model '{c.model}' isn't on the {c.provider} gateway. Check GET /models.")
    if r.status_code == 429:
        raise LLMError(f"The {c.provider} gateway is rate-limiting us. Try again shortly.")
    if r.status_code != 200:
        raise LLMError(f"The {c.provider} gateway returned HTTP {r.status_code}: {r.text[:200]}")
    return r.json(), r.headers.get(ADDONS_HEADER, "")


class FallbackLLM:
    """Try each model in order until one answers. The reply's provider and model say which."""

    def __init__(self, *chain: LLM):
        self.chain = chain
        self.model = getattr(chain[0], "model", "?")

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply:
        errors = []
        for llm in self.chain:
            try:
                return await llm.chat(messages, tools)
            except LLMError as e:
                errors.append(str(e))
        raise LLMError(" Then: ".join(errors))


def build_llm(model: str | None = None, *, background: bool = False, fallback: bool = True,
              options: dict | None = None, format: str | None = None,
              transport: httpx.AsyncBaseTransport | None = None) -> LLM:
    """The configured model. `model` overrides the ID; `background` picks LLM_BACKGROUND_MODEL.

    `transport` lets the memory evals record every request body actually sent.
    """
    s = get_settings()
    local = OllamaLLM(s.ollama_base_url, s.ollama_model, s.llm_timeout_s, options=options, format=format,
                      transport=transport)
    if s.llm_provider == "ollama":
        return local
    if s.llm_provider == "asu":
        model = model or (background and s.llm_background_model) or s.llm_primary_model
        extra = s.llm_primary_extra if model == s.llm_primary_model else {}
        if problem := thinking_off_problem(model, extra):
            raise LLMError(problem)
        primary = OpenAICompatLLM(s.llm_primary_base_url, s.llm_primary_api_key.get_secret_value(), model, s.llm_timeout_s,
                                  options={**extra, **(options or {})} or None, format=format,
                                  transport=transport)
        if not fallback:
            return primary
        chain: list[LLM] = [primary]
        if s.llm_fallback_model and s.llm_fallback_model != model:
            chain.append(OpenAICompatLLM(s.llm_fallback_base_url or s.llm_primary_base_url,
                                         (s.llm_fallback_api_key or s.llm_primary_api_key).get_secret_value(),
                                         s.llm_fallback_model, s.llm_timeout_s, options=options, format=format,
                                         transport=transport))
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
                                s.llm_embedding_model, s.llm_timeout_s, transport=transport)


def get_llm() -> LLM:
    return build_llm()
