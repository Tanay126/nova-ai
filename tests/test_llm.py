import asyncio

import httpx
import pytest

from app.llm import LLMError, OllamaLLM


def _llm(handler) -> OllamaLLM:
    return OllamaLLM("http://ollama.test", "llama3.1:8b", timeout_s=1, transport=httpx.MockTransport(handler))


def _run(coro):
    return asyncio.run(coro)


def test_reply_text_and_token_counts():
    def handler(req):
        return httpx.Response(200, json={
            "message": {"role": "assistant", "content": " Anytime. "},
            "prompt_eval_count": 42, "eval_count": 3,
        })

    reply = _run(_llm(handler).chat([{"role": "user", "content": "thanks man"}]))
    assert reply.text == "Anytime."
    assert (reply.input_tokens, reply.output_tokens) == (42, 3)
    assert reply.provider == "ollama"


def test_tool_calls_parsed():
    def handler(req):
        return httpx.Response(200, json={"message": {"content": "", "tool_calls": [
            {"function": {"name": "get_time", "arguments": {"tz": "UTC"}}}]}})

    reply = _run(_llm(handler).chat([], tools=[{"type": "function"}]))
    assert reply.tool_calls[0].name == "get_time"
    assert reply.tool_calls[0].arguments == {"tz": "UTC"}


def test_connection_error_is_readable():
    def handler(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(LLMError, match="ollama serve"):
        _run(_llm(handler).chat([]))


def test_timeout_is_readable():
    def handler(req):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(LLMError, match="longer than"):
        _run(_llm(handler).chat([]))


def test_missing_model_is_readable():
    def handler(req):
        return httpx.Response(404, json={"error": "model 'llama3.1:8b' not found"})

    with pytest.raises(LLMError, match="ollama pull"):
        _run(_llm(handler).chat([]))


def test_options_and_format_sent():
    seen = {}

    def handler(req):
        import json
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"message": {"content": "{}"}})

    llm = OllamaLLM("http://ollama.test", "m", transport=httpx.MockTransport(handler),
                    options={"temperature": 0}, format="json")
    _run(llm.chat([]))
    assert seen["options"] == {"temperature": 0} and seen["format"] == "json"
