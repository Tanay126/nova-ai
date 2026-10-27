"""The one place NOVA talks to a language model.

Nothing else in the codebase imports a model SDK, so the provider can change
without a rewrite. Phase 1: Ollama over plain HTTP. The optional Groq
fallback slots in behind the same interface.
"""
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from app.config import get_settings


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
    model: str = ""


class LLM(Protocol):
    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply: ...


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


def get_llm() -> LLM:
    s = get_settings()
    if s.llm_provider == "ollama":
        return OllamaLLM(s.ollama_base_url, s.ollama_model, s.llm_timeout_s)
    raise LLMError(f"Provider '{s.llm_provider}' isn't implemented yet.")
