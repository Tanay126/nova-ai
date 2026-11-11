# Synthetic data only. Sub-step 3.0: every gateway request carries `x-obleth-boons: off` (ASU gateway add-ons such as
# web_search off), on every code path including failover to glm-5-3; the serving model and any add-on metadata the
# gateway reports are recorded (never content); the startup check names models with active add-ons; /health fails
# if a chat model has web_search and the header isn't sent.
import asyncio
import json
import logging

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import addons, config
from app import llm as llm_mod
from app.llm import ADDONS_HEADER, build_embedder, build_llm
from app.main import app, get_llm, get_memory, get_store
from app.store import Store
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import MemoryStore
from tests.test_telemetry import exporter

KEY = "sk-test-NOT-A-REAL-KEY"
PRIMARY, FALLBACK, BACKGROUND, EMBED = "qwen35-27b", "glm-5-3", "gemma4-31b-it", "qwen3-embedding-8b"


@pytest.fixture
def gateway_env(monkeypatch):
    for k, v in {"LLM_PROVIDER": "asu", "LLM_PRIMARY_BASE_URL": "https://gateway.test/v1", "LLM_PRIMARY_API_KEY": KEY,
                 "LLM_PRIMARY_MODEL": PRIMARY, "LLM_PRIMARY_EXTRA": '{"chat_template_kwargs": {"enable_thinking": false}}',
                 "LLM_FALLBACK_MODEL": FALLBACK, "LLM_FALLBACK_BASE_URL": "", "LLM_FALLBACK_API_KEY": "",
                 "LLM_BACKGROUND_MODEL": BACKGROUND, "LLM_EMBEDDING_MODEL": EMBED, "LLM_LOCAL_FALLBACK": ""}.items():
        monkeypatch.setenv(k, v)
    config.get_settings.cache_clear()
    yield config.get_settings()
    config.get_settings.cache_clear()


class Gateway:
    """A recording stand-in for the gateway: every request's path, model and headers; scripted failures."""

    def __init__(self, fail_models=(), addons_reported=None, extractor_ops=None):
        self.requests, self.fail_models = [], set(fail_models)
        self.addons_reported = addons_reported or {}  # model -> value of the x-obleth-boons response header
        self.extractor_ops = extractor_ops or []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        model = body.get("model")
        self.requests.append({"path": request.url.path, "model": model, "headers": dict(request.headers),
                              "content": request.content})
        headers = {ADDONS_HEADER: self.addons_reported[model]} if model in self.addons_reported else {}
        if model in self.fail_models:
            return httpx.Response(500, text="model server error")
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": i, "embedding": [1.0, 0.0, 0.0]}
                                                      for i in range(len(body["input"]))]})
        if body.get("response_format"):  # the extractor (JSON mode)
            return httpx.Response(200, headers=headers, json={"choices": [{"message": {"content": json.dumps(
                {"ops": self.extractor_ops})}}]})
        return httpx.Response(200, headers=headers, json={"choices": [{"message": {"content": "Sure."}}]})

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)


def assert_addons_off(requests):
    """The check every test uses: a gateway request without the header fails."""
    assert requests, "no gateway requests were recorded"
    missing = [(r["path"], r["model"]) for r in requests if r["headers"].get(ADDONS_HEADER) != "off"]
    assert not missing, f"requests without {ADDONS_HEADER}: off: {missing}"


def run(coro):
    return asyncio.run(coro)


def test_every_adapter_path_sends_addons_off(gateway_env):
    gw = Gateway()
    run(build_llm(transport=gw.transport).chat([{"role": "user", "content": "hi"}]))  # chat
    run(build_llm(background=True, format="json", transport=gw.transport).chat(  # extractor / background model
        [{"role": "user", "content": "extract"}]))
    run(build_llm(transport=gw.transport).chat([{"role": "user", "content": "probe"}],  # tool-call path (3.2 probe)
                                               tools=[{"type": "function", "function": {"name": "get_probe_value",
                                                                                        "parameters": {}}}]))
    run(build_embedder(transport=gw.transport).embed(["header probe"]))  # embeddings
    assert {(r["path"].rsplit("/", 1)[-1], r["model"]) for r in gw.requests} == {
        ("completions", PRIMARY), ("completions", BACKGROUND), ("embeddings", EMBED)}
    assert_addons_off(gw.requests)


def test_failover_to_glm_sends_addons_off_and_records_the_serving_model(gateway_env):
    gw = Gateway(fail_models={PRIMARY}, addons_reported={FALLBACK: "none"})
    reply = run(build_llm(transport=gw.transport).chat([{"role": "user", "content": "hi"}]))
    assert [r["model"] for r in gw.requests] == [PRIMARY, FALLBACK]  # primary failed, glm-5-3 answered
    assert_addons_off(gw.requests)
    assert reply.model == FALLBACK and reply.addons == "none"


def test_the_check_catches_a_missing_header(gateway_env, monkeypatch):
    monkeypatch.setattr(llm_mod, "gateway_headers", lambda key: {"Authorization": f"Bearer {key}"})
    gw = Gateway()
    run(build_llm(transport=gw.transport).chat([{"role": "user", "content": "hi"}]))
    with pytest.raises(AssertionError, match="without x-obleth-boons"):
        assert_addons_off(gw.requests)


def test_a_full_turn_with_failover_extraction_and_recall_sends_addons_off_everywhere(gateway_env):
    """/chat end to end: chat fails over to glm-5-3, the extractor and the embedder all go through the recorder."""
    exporter.clear()
    gw = Gateway(fail_models={PRIMARY}, addons_reported={FALLBACK: "web_search", BACKGROUND: "none"},
                 extractor_ops=[{"op": "add", "type": "profile", "content": "Studies industrial design.",
                                 "source": "stated"}])
    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    keeper = MemoryKeeper(mem, build_llm(background=True, options={"temperature": 0}, format="json",
                                         transport=gw.transport),
                          Recaller(mem, build_embedder(transport=gw.transport)))
    chat_store = Store(":memory:")
    app.dependency_overrides[get_llm] = lambda: build_llm(transport=gw.transport)
    app.dependency_overrides[get_store] = lambda: chat_store
    app.dependency_overrides[get_memory] = lambda: keeper
    try:
        with TestClient(app) as c:
            first = c.post("/chat", json={"text": "I study industrial design."}).json()
            c.post("/chat", json={"text": "what should I cook tonight?"})  # waits for the first turn's learning
    finally:
        app.dependency_overrides.clear()
    paths = {(r["path"].rsplit("/", 1)[-1], r["model"]) for r in gw.requests}
    assert {("completions", PRIMARY), ("completions", FALLBACK), ("completions", BACKGROUND),
            ("embeddings", EMBED)} <= paths
    assert_addons_off(gw.requests)
    assert first["model"] == FALLBACK
    # metadata recorded on spans: which model answered and what add-ons the gateway reported; never content
    spans = exporter.get_finished_spans()
    chat_spans = [s for s in spans if s.name == "llm.chat"]
    assert chat_spans[0].attributes["gen_ai.response.model"] == FALLBACK
    assert chat_spans[0].attributes["nova.gateway.addons"] == "web_search"
    learn = [s for s in spans if s.name == "memory.learn"][0]
    assert learn.attributes["gen_ai.response.model"] == BACKGROUND
    assert learn.attributes["nova.gateway.addons"] == "none"
    for s in spans:
        assert "industrial design" not in json.dumps(dict(s.attributes or {}))


MODELS_LISTING = {"data": [
    {"id": PRIMARY, "boon_details": {}},
    {"id": FALLBACK, "boon_details": {"web_search": {"active": True, "helper_model": "searxng-search"},
                                      "vision": {"active": True}, "image_generation": {"active": False}}},
    {"id": BACKGROUND, "boon_details": {}},
    {"id": EMBED},
]}


def models_transport(listing=MODELS_LISTING, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(dict(request.headers))
        return httpx.Response(200, json=listing)
    return httpx.MockTransport(handler)


def test_startup_check_names_models_with_active_addons(gateway_env, caplog):
    caplog.set_level(logging.WARNING, logger="nova.addons")
    seen = []
    st = run(addons.check(gateway_env, transport=models_transport(seen=seen)))
    assert st.checked and st.active == {FALLBACK: ["vision", "web_search"]}
    assert seen[0].get(ADDONS_HEADER) == "off"
    assert "glm-5-3" in caplog.text and "web_search" in caplog.text and "x-obleth-boons: off" in caplog.text
    assert KEY not in caplog.text
    ok, details = addons.health(st)
    assert ok and details["header_off_sent"] is True


def test_health_fails_when_a_chat_model_has_web_search_and_the_header_is_missing(gateway_env, monkeypatch):
    st = run(addons.check(gateway_env, transport=models_transport()))
    monkeypatch.setattr(addons, "gateway_headers", lambda key: {"Authorization": f"Bearer {key}"})
    monkeypatch.setattr(addons, "STATUS", st)
    with TestClient(app) as c:
        r = c.get("/health")
    assert r.status_code == 503 and r.json()["status"] == "fail"
    assert "glm-5-3" in r.json()["gateway_addons"]["problem"]


def test_health_is_ok_with_the_header_even_when_addons_are_active(gateway_env, monkeypatch):
    monkeypatch.setattr(addons, "STATUS", run(addons.check(gateway_env, transport=models_transport())))
    with TestClient(app) as c:
        r = c.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert r.json()["gateway_addons"]["active"] == {FALLBACK: ["vision", "web_search"]}


def test_a_failed_check_is_reported_not_fatal(gateway_env, caplog):
    def down(request):
        raise httpx.ConnectError("no route")
    st = run(addons.check(gateway_env, transport=httpx.MockTransport(down)))
    assert not st.checked and st.error == "couldn't read /models: ConnectError"
    assert addons.health(st)[0] is True  # unchecked isn't a failure; the header is still sent
    assert KEY not in caplog.text


JUDGE = "gpt-oss-120b"


def listing_with_judge(boons):
    return {"data": MODELS_LISTING["data"] + [{"id": JUDGE, "boon_details": boons}]}


def test_startup_check_covers_the_eval_judge(gateway_env, caplog):
    """gpt-oss-120b showed vision active on 2026-11-11 (it had none on 2026-11-02); the check must name it."""
    caplog.set_level(logging.WARNING, logger="nova.addons")
    assert gateway_env.llm_judge_model == JUDGE and JUDGE in addons.chat_models(gateway_env)
    st = run(addons.check(gateway_env, transport=models_transport(listing_with_judge({"vision": {"active": True}}))))
    assert st.active == {FALLBACK: ["vision", "web_search"], JUDGE: ["vision"]}
    assert JUDGE in caplog.text and KEY not in caplog.text
    assert addons.health(st)[0] is True  # vision with the header sent isn't a failure


def test_health_fails_when_the_judge_has_web_search_and_the_header_is_missing(gateway_env, monkeypatch):
    st = run(addons.check(gateway_env, transport=models_transport(
        listing_with_judge({"web_search": {"active": True}}))))
    monkeypatch.setattr(addons, "gateway_headers", lambda key: {"Authorization": f"Bearer {key}"})
    ok, details = addons.health(st)
    assert not ok and JUDGE in details["problem"]


def test_an_empty_judge_setting_is_skipped(gateway_env, monkeypatch):
    monkeypatch.setenv("LLM_JUDGE_MODEL", "")
    config.get_settings.cache_clear()
    assert config.get_settings().llm_judge_model == ""
    assert "" not in addons.chat_models(config.get_settings())
    assert JUDGE not in addons.chat_models(config.get_settings())
