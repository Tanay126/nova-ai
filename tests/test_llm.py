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


# --- OpenAI-compatible adapter (ASU gateway) and fallback ---

from app.llm import FallbackLLM, LLMReply, OpenAICompatLLM  # noqa: E402


def _oa(handler, **kw) -> OpenAICompatLLM:
    return OpenAICompatLLM("http://asu.test/v1", "sk-secret", "glm-5-3", timeout_s=1,
                           transport=httpx.MockTransport(handler), **kw)


def _completion(message: dict, usage: dict | None = None) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": message}], "usage": usage or {}})


def test_openai_reply_tokens_and_auth():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers["authorization"]
        seen["url"] = str(req.url)
        return _completion({"content": "<think>hmm</think> Anytime. "},
                           {"prompt_tokens": 40, "completion_tokens": 2})

    reply = _run(_oa(handler).chat([{"role": "user", "content": "thanks"}]))
    assert reply.text == "Anytime."
    assert (reply.input_tokens, reply.output_tokens) == (40, 2)
    assert (reply.provider, reply.model) == ("asu", "glm-5-3")
    assert seen == {"auth": "Bearer sk-secret", "url": "http://asu.test/v1/chat/completions"}


def test_openai_tool_call_arguments_are_parsed_from_json_string():
    def handler(req):
        return _completion({"content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "get_time", "arguments": '{"tz": "UTC"}'}}]})

    reply = _run(_oa(handler).chat([], tools=[{"type": "function"}]))
    assert (reply.tool_calls[0].id, reply.tool_calls[0].name) == ("c1", "get_time")
    assert reply.tool_calls[0].arguments == {"tz": "UTC"}


def test_openai_temperature_and_json_mode_sent():
    seen = {}

    def handler(req):
        import json
        seen.update(json.loads(req.content))
        return _completion({"content": "{}"})

    _run(_oa(handler, options={"temperature": 0}, format="json").chat([]))
    assert seen["temperature"] == 0 and seen["response_format"] == {"type": "json_object"}


def test_openai_bad_key_is_readable_and_never_leaks_key():
    with pytest.raises(LLMError, match="rejected the API key") as e:
        _run(_oa(lambda req: httpx.Response(401, text="nope")).chat([]))
    assert "sk-secret" not in str(e.value)


def test_openai_unknown_model_is_readable():
    with pytest.raises(LLMError, match="GET /models"):
        _run(_oa(lambda req: httpx.Response(404, text="model not found")).chat([]))


class _Fixed:
    def __init__(self, reply=None, error=None):
        self.reply, self.error = reply, error

    async def chat(self, messages, tools=None):
        if self.error:
            raise LLMError(self.error)
        return self.reply


def test_fallback_answers_when_primary_fails():
    llm = FallbackLLM(_Fixed(error="gateway down"), _Fixed(LLMReply(text="hi", provider="ollama")))
    assert _run(llm.chat([])).provider == "ollama"


def test_fallback_chain_tries_in_order():
    llm = FallbackLLM(_Fixed(error="qwen down"), _Fixed(LLMReply(text="hi", model="glm-5-3")),
                      _Fixed(LLMReply(text="hi", model="llama3.1:8b")))
    assert _run(llm.chat([])).model == "glm-5-3"


def test_fallback_error_names_every_failure():
    llm = FallbackLLM(_Fixed(error="qwen down."), _Fixed(error="glm down."), _Fixed(error="ollama down"))
    with pytest.raises(LLMError, match="qwen down. Then: glm down. Then: ollama down"):
        _run(llm.chat([]))


def _asu_env(monkeypatch, **env):
    from app.config import get_settings
    base = {"LLM_PROVIDER": "asu", "LLM_PRIMARY_BASE_URL": "http://asu.test/v1", "LLM_PRIMARY_API_KEY": "k",
            "LLM_PRIMARY_MODEL": "qwen35-27b",
            "LLM_PRIMARY_EXTRA": '{"chat_template_kwargs": {"enable_thinking": false}}',
            "LLM_FALLBACK_MODEL": "glm-5-3", "LLM_LOCAL_FALLBACK": "ollama"}
    for k, v in {**base, **env}.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()


def test_build_llm_chain_and_extra_only_on_primary(monkeypatch):
    from app.llm import build_llm
    _asu_env(monkeypatch)
    llm = build_llm()
    assert [getattr(x, "model") for x in llm.chain] == ["qwen35-27b", "glm-5-3", "llama3.1:8b"]
    assert llm.chain[0].options == {"chat_template_kwargs": {"enable_thinking": False}}
    assert llm.chain[1].options is None  # glm never gets qwen's settings
    assert build_llm("glm-5-3", fallback=False).options is None


def test_build_llm_refuses_thinking_model_without_extra(monkeypatch):
    from app.llm import build_llm
    _asu_env(monkeypatch)
    with pytest.raises(LLMError, match="thinks by default"):
        build_llm("qwen36-27b", fallback=False)  # an override never inherits the primary's extra


from app.llm import OpenAICompatEmbedder, build_embedder  # noqa: E402


def _emb(handler) -> OpenAICompatEmbedder:
    return OpenAICompatEmbedder("https://gw.test/v1", "sk-secret", "fake-embed-1", timeout_s=1,
                                transport=httpx.MockTransport(handler))


def test_embeddings_returned_in_input_order():
    def handler(req):
        assert req.url.path == "/v1/embeddings" and req.headers["authorization"] == "Bearer sk-secret"
        return httpx.Response(200, json={"data": [{"index": 1, "embedding": [0.0, 1.0]},
                                                  {"index": 0, "embedding": [1.0, 0.0]}]})

    assert _run(_emb(handler).embed(["a", "b"])) == [[1.0, 0.0], [0.0, 1.0]]


def test_embeddings_count_mismatch_and_errors_are_readable():
    with pytest.raises(LLMError, match="1 embeddings for 2 texts"):
        _run(_emb(lambda req: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]}))
             .embed(["a", "b"]))
    with pytest.raises(LLMError, match="rate-limiting") as e:
        _run(_emb(lambda req: httpx.Response(429, text="slow down")).embed(["a"]))
    assert "sk-secret" not in str(e.value)


def test_no_texts_no_request():
    assert _run(_emb(lambda req: pytest.fail("no request expected")).embed([])) == []


def test_build_embedder_needs_gateway_and_model(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    assert build_embedder() is None
