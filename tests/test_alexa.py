import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.deps import get_memory, get_store
from app.llm import LLMReply, get_lane_b_llm, get_llm
from app.store import Store
from channels import alexa
from channels.alexa_verify import VerificationError, check_cert_url, check_timestamp
from memory.learn import MemoryKeeper
from memory.store import MemoryStore

SKILL, USER = "amzn1.ask.skill.test", "amzn1.ask.account.TANAY"


class FakeLLM:
    def __init__(self, reply="Anytime.", delay=0.0):
        self.reply, self.delay, self.calls = reply, delay, []

    async def chat(self, messages, tools=None):
        self.calls.append(messages)
        if self.delay:
            await asyncio.sleep(self.delay)
        return LLMReply(text=self.reply, input_tokens=5, output_tokens=2, provider="fake", model="fake-1")


def req(rtype="IntentRequest", query=None, intent="CatchAllIntent", user=USER, skill=SKILL):
    r = {"type": rtype, "requestId": "r1", "timestamp": datetime.now(UTC).isoformat()}
    if rtype == "IntentRequest":
        r["intent"] = {"name": intent, "slots": {"query": {"name": "query", "value": query}} if query else {}}
    return {"version": "1.0", "request": r,
            "context": {"System": {"application": {"applicationId": skill}, "user": {"userId": user}}}}


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("ALEXA_ENABLED", "1")
    monkeypatch.setenv("ALEXA_SKILL_ID", SKILL)
    monkeypatch.setenv("ALEXA_ALLOWED_USER_IDS", USER)
    from app import config
    config.get_settings.cache_clear()
    alexa._held.clear()
    alexa._running.clear()
    store, llm = Store(":memory:"), FakeLLM()
    app = alexa.build_app(verify=False)
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_llm] = lambda: llm
    app.dependency_overrides[get_lane_b_llm] = lambda: llm
    keeper = MemoryKeeper(MemoryStore(":memory:"), FakeLLM(reply='{"ops": []}'))
    app.dependency_overrides[get_memory] = lambda: keeper
    with TestClient(app) as client:  # one event loop for the whole test, as under uvicorn
        yield client, store, llm


def speech(r):
    return r.json()["response"]["outputSpeech"]["ssml"]


def test_turn_goes_through_the_shared_agent_and_thread(setup):
    client, store, llm = setup
    llm.reply = "**Two** things today:\n- lab at 3\n- gym"
    r = client.post("/alexa", json=req(query="what's on today"))
    assert speech(r) == "<speak>Two things today: lab at 3 gym</speak>"
    assert r.json()["response"]["shouldEndSession"] is False
    rows = store.recent()
    assert [(m["role"], m["channel"]) for m in rows] == [("user", "alexa"), ("assistant", "alexa")]


def test_prompt_is_identical_to_web_chat(setup):
    """No prompt change for voice: the system prompt Alexa turns get is the one web turns get."""
    from app.main import app as main_app
    client, store, llm = setup
    client.post("/alexa", json=req(query="thanks man"))
    main_app.dependency_overrides[get_store] = lambda: Store(":memory:")
    web_llm = FakeLLM()
    main_app.dependency_overrides[get_llm] = lambda: web_llm
    main_app.dependency_overrides[get_memory] = lambda: MemoryKeeper(MemoryStore(":memory:"),
                                                                     FakeLLM(reply='{"ops": []}'))
    try:
        TestClient(main_app).post("/chat", json={"text": "thanks man"})
    finally:
        main_app.dependency_overrides.clear()
    strip_clock = lambda m: [x for x in m[0]["content"].splitlines() if not x[:1].isdigit()]  # noqa: E731
    assert llm.calls[0][0]["role"] == web_llm.calls[0][0]["role"] == "system"
    assert len(llm.calls[0][0]["content"]) == len(web_llm.calls[0][0]["content"]) or \
        strip_clock(llm.calls[0]) == strip_clock(web_llm.calls[0])


def test_off_by_default(setup, monkeypatch):
    client, _, llm = setup
    monkeypatch.setenv("ALEXA_ENABLED", "0")
    from app.config import get_settings
    get_settings.cache_clear()
    assert client.post("/alexa", json=req(query="hi")).status_code == 404
    assert llm.calls == []


def test_wrong_skill_refused(setup):
    client, _, llm = setup
    assert client.post("/alexa", json=req(query="hi", skill="amzn1.ask.skill.other")).status_code == 400
    assert llm.calls == []


def test_unknown_user_refused_without_a_turn(setup):
    client, store, llm = setup
    r = client.post("/alexa", json=req(query="what do you know about me", user="amzn1.ask.account.SOMEONE"))
    assert alexa.NOT_SET_UP in speech(r) and r.json()["response"]["shouldEndSession"] is True
    assert llm.calls == [] and store.recent() == []


def test_signature_required():
    with TestClient(alexa.build_app()) as c:  # verify=True, the production default
        import os
        os.environ.update(ALEXA_ENABLED="1", ALEXA_SKILL_ID=SKILL, ALEXA_ALLOWED_USER_IDS=USER)
        try:
            assert c.post("/alexa", json=req(query="hi")).status_code == 400
        finally:
            for k in ("ALEXA_ENABLED", "ALEXA_SKILL_ID", "ALEXA_ALLOWED_USER_IDS"):
                os.environ.pop(k)


def test_public_app_has_nothing_else():
    c = TestClient(alexa.build_app(verify=False))
    for path in ("/chat", "/history", "/memory", "/health", "/docs", "/openapi.json", "/"):
        assert c.get(path).status_code in (404, 405)


def test_lane_b_reply_is_not_spoken(setup, monkeypatch):
    client, _, llm = setup
    llm.reply = "Your 3pm with the dean moved to 4."
    monkeypatch.setattr(alexa, "_reply_lane", lambda store, trace: "B")
    r = client.post("/alexa", json=req(query="what's my week look like"))
    assert "dean" not in speech(r) and "web chat" in speech(r)


def test_launch_stop_help(setup):
    client, _, llm = setup
    assert "What's up" in speech(client.post("/alexa", json=req("LaunchRequest")))
    stop = client.post("/alexa", json=req(intent="AMAZON.StopIntent")).json()["response"]
    assert stop["shouldEndSession"] is True
    assert llm.calls == []


def test_slow_turn_is_held_then_fetched(setup, monkeypatch):
    client, _, llm = setup
    monkeypatch.setenv("ALEXA_SOFT_DEADLINE_S", "2.2")
    monkeypatch.setattr(alexa, "PROGRESS_AFTER_S", 0.2)
    llm.reply, llm.delay = "Three new emails, none urgent.", 2.6
    assert "taking a bit" in speech(client.post("/alexa", json=req(query="check my inbox")))
    time.sleep(0.8)
    assert "none urgent" in speech(client.post("/alexa", json=req(query="what did you find")))


@pytest.mark.parametrize("url", ["https://s3.amazonaws.com/echo.api/echo-api-cert.pem",
                                 "https://s3.amazonaws.com:443/echo.api/../echo.api/c.pem",
                                 "HTTPS://S3.AMAZONAWS.COM/echo.api/c.pem"])
def test_cert_url_ok(url):
    check_cert_url(url)


@pytest.mark.parametrize("url", ["http://s3.amazonaws.com/echo.api/c.pem", "https://notamazon.com/echo.api/c.pem",
                                 "https://s3.amazonaws.com/EcHo.aPi/c.pem", "https://s3.amazonaws.com/x/c.pem",
                                 "https://s3.amazonaws.com:563/echo.api/c.pem",
                                 "https://s3.amazonaws.com/echo.api/../x/c.pem"])
def test_cert_url_bad(url):
    with pytest.raises(VerificationError):
        check_cert_url(url)


def test_timestamp_window():
    check_timestamp(datetime.now(UTC).isoformat())
    with pytest.raises(VerificationError):
        check_timestamp((datetime.now(UTC) - timedelta(minutes=5)).isoformat())
