"""The one place NOVA talks to a language model.

Phase 0: interface only. Phase 1 adds the Ollama implementation and the
optional Groq fallback. Nothing else in the codebase imports a model SDK,
so the provider can change without a rewrite.
"""
from dataclasses import dataclass, field
from typing import Protocol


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


class LLM(Protocol):
    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMReply: ...


def get_llm() -> LLM:
    raise NotImplementedError("The model adapter arrives in Phase 1 (Talk).")
