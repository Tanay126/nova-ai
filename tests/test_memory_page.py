# Synthetic data only. The memory page: local-only gate, sensitive text kept out of lists, logs and the gateway.
import asyncio
import io
import json
import logging
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import config
from app.config import Settings, get_settings
from app.llm import LLMReply, OpenAICompatEmbedder
from app.main import app, get_llm, get_memory, get_store
from app.store import Store
from memory.learn import MemoryKeeper
from memory.recall import Recaller
from memory.store import MemoryStore

ROOT = Path(__file__).parent.parent
SECRET = "His cousin Theo is in rehab in Tucson."  # synthetic
UI = {"X-NOVA-UI": "1"}


class FakeLLM:
    def __init__(self, reply="Sure."):
        self.reply, self.calls = reply, []

    async def chat(self, messages, tools=None):
        self.calls.append(messages)
        return LLMReply(text=self.reply, provider="fake", model="fake-1")


class Gateway:
    """A recording stand-in for the embeddings endpoint: every request body that would leave the machine."""

    def __init__(self):
        self.bodies: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(request.content.decode())
        texts = json.loads(request.content)["input"]
        return httpx.Response(200, json={"data": [{"index": i, "embedding": [1.0, 0.5]} for i in range(len(texts))]})

    def embedder(self):
        return OpenAICompatEmbedder("https://gateway.test/v1", "k", "fake-embed-1",
                                    transport=httpx.MockTransport(self.handler))


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("NOVA_LOCAL_UI", "1")
    monkeypatch.setattr(config, "in_container", lambda: False)
    get_settings.cache_clear()
    gateway = Gateway()
    mem = MemoryStore(":memory:", key=Fernet.generate_key().decode())
    keeper = MemoryKeeper(mem, FakeLLM('{"ops": []}'), Recaller(mem, gateway.embedder()))
    chat_llm = FakeLLM()
    app.dependency_overrides[get_memory] = lambda: keeper
    app.dependency_overrides[get_store] = lambda: Store(":memory:")
    app.dependency_overrides[get_llm] = lambda: chat_llm
    client = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000), headers=UI)
    yield client, mem, gateway, chat_llm
    app.dependency_overrides.clear()


def post(client, path, body=None, **kw):
    return client.post(f"/memory/api{path}", json=body if body is not None else {}, **kw)


def add(mem, content, **kw):
    kw.setdefault("source", "stated")
    return mem.add(kw.pop("type", "person"), content, actor="test", **kw)


def raw_dump(mem) -> str:
    return "\n".join(str(tuple(r)) for t in ("memories", "memory_log", "memory_embeddings")
                     for r in mem.conn.execute(f"SELECT * FROM {t}"))


# --- 1. off by default, local only ---

def test_off_by_default(monkeypatch):
    monkeypatch.delenv("NOVA_LOCAL_UI", raising=False)
    get_settings.cache_clear()
    assert Settings(_env_file=None).nova_local_ui is False
    client = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000), headers=UI)
    assert client.get("/memory").status_code == 404
    assert client.post("/memory/api/list", json={}).status_code == 404


def test_off_inside_a_container_even_when_set(env, monkeypatch):
    client = env[0]
    monkeypatch.setattr(config, "in_container", lambda: True)
    assert client.get("/memory").status_code == 404 and post(client, "/list").status_code == 404


def test_docker_image_never_enables_it():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "ENV NOVA_LOCAL_UI=0" in dockerfile and "NOVA_LOCAL_UI=1" not in dockerfile
    assert ".env" in (ROOT / ".dockerignore").read_text().split()  # a local .env can't switch it on in the image


@pytest.mark.parametrize("header", ["X-Forwarded-For", "Forwarded", "X-Real-IP", "Via", "X-Forwarded-Host",
                                    "X-Forwarded-Proto", "True-Client-IP", "CF-Connecting-IP"])
def test_proxy_headers_are_refused(env, header):
    client = env[0]
    value = "for=127.0.0.1" if header == "Forwarded" else "127.0.0.1"
    assert client.get("/memory", headers={header: value}).status_code == 403
    r = post(client, "/list", headers={header: value})
    assert r.status_code == 403 and "Proxied" in r.json()["detail"]


def test_non_loopback_client_wrong_host_and_foreign_origin_are_refused(env):
    _, mem, _, _ = env
    add(mem, "Plays bass in a garage band.")
    lan = TestClient(app, base_url="http://127.0.0.1:8000", client=("192.168.1.20", 50000), headers=UI)
    assert lan.get("/memory").status_code == 403 and post(lan, "/list").status_code == 403
    rebound = TestClient(app, base_url="http://evil.example:8000", client=("127.0.0.1", 50000), headers=UI)
    assert post(rebound, "/list").status_code == 403  # DNS rebinding: loopback client, foreign Host
    assert post(env[0], "/list", headers={"Origin": "https://evil.example"}).status_code == 403
    assert post(env[0], "/list", headers={"Origin": "http://localhost:8000"}).status_code == 200
    localhost = TestClient(app, base_url="http://localhost:8000", client=("::1", 50000), headers=UI)
    assert post(localhost, "/list").status_code == 200


def test_api_needs_the_ui_header_and_a_json_body(env):
    client, mem, _, _ = env
    m = add(mem, "Plays bass in a garage band.")
    bare = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000))
    assert bare.post(f"/memory/api/memories/{m.id}/forget", json={"expect": [m.id]}).status_code == 403
    form = client.post(f"/memory/api/memories/{m.id}/forget", data={"expect": m.id})
    assert form.status_code == 415
    assert mem.get(m.id).status == "active"


def test_page_is_served_with_no_store_and_no_framing(env):
    r = env[0].get("/memory")
    assert r.status_code == 200 and "What NOVA knows" in r.text
    assert r.headers["cache-control"] == "no-store" and r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


# --- 2-3. list and reveal ---

def test_list_groups_labels_and_never_contains_sensitive_text(env):
    client, mem, _, _ = env
    add(mem, "Studies industrial design.", type="profile")
    g = add(mem, "Seems to prefer mornings.", type="observation", source="inferred", message_id=4)
    s = add(mem, SECRET, sensitive=True, entities=["Theo"])
    r = post(client, "/list")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "rehab" not in r.text and "Theo" not in r.text
    body = r.json()
    assert body["held_back_label"] == "held back from chat until routing is decided"
    assert [g_["type"] for g_ in body["groups"]] == ["profile", "person", "observation"]
    views = {m["id"]: m for grp in body["groups"] for m in grp["memories"]}
    assert views[s.id]["held_back"] and views[s.id]["content"] is None
    assert (views[g.id]["source"], views[g.id]["confidence"], views[g.id]["source_message_id"]) == ("inferred", 0.6, 4)


def test_reveal_returns_one_memory_with_no_store(env):
    client, mem, _, _ = env
    s = add(mem, SECRET, sensitive=True)
    r = post(client, f"/memories/{s.id}/reveal")
    assert r.status_code == 200 and r.json()["content"] == SECRET
    assert r.headers["cache-control"] == "no-store" and r.headers["pragma"] == "no-cache"
    assert post(client, "/memories/nope/reveal").status_code == 404


# --- 4. edit, confirm, delete ---

def test_edit_is_a_logged_update_by_him_and_a_sensitive_edit_never_reaches_the_gateway(env):
    client, mem, gateway, _ = env
    plain = add(mem, "Plays bass in a garage band.")
    s = add(mem, SECRET, sensitive=True)
    r1 = post(client, f"/memories/{plain.id}/edit", {"content": "Plays bass and keys in a garage band."})
    r2 = post(client, f"/memories/{s.id}/edit", {"content": "His cousin Theo is in rehab in Phoenix."})
    assert r1.status_code == r2.status_code == 200
    assert r2.json()["content"] is None and "Phoenix" not in r2.text
    assert [e["actor"] for e in mem.log(2)] == ["user", "user"]
    assert mem.get(plain.id).status == mem.get(s.id).status == "superseded"
    assert "Phoenix" not in raw_dump(mem) and "rehab" not in raw_dump(mem)  # stays encrypted
    asyncio.run(mem_recaller(mem, gateway).sync())
    sent = "\n".join(gateway.bodies)
    assert "bass and keys" in sent and "rehab" not in sent and "Theo" not in sent


def mem_recaller(mem, gateway):
    return Recaller(mem, gateway.embedder())


def test_confirm_makes_an_inferred_memory_stated(env):
    client, mem, _, _ = env
    g = add(mem, "Seems to prefer mornings.", type="observation", source="inferred")
    r = post(client, f"/memories/{g.id}/confirm")
    assert r.status_code == 200 and (r.json()["source"], r.json()["confidence"]) == ("stated", 1.0)
    assert post(client, f"/memories/{r.json()['id']}/confirm").status_code == 409


def test_delete_shows_what_goes_first_and_refuses_a_stale_preview(env):
    client, mem, _, _ = env
    gym = add(mem, "Lifts at the campus gym at 7am.", type="profile")
    busy = add(mem, "Busy early mornings.", type="observation", source="inferred", derived_from=[gym.id])
    secret = add(mem, SECRET, sensitive=True, source="inferred", type="observation", derived_from=[gym.id])
    p = post(client, f"/memories/{gym.id}/forget-preview").json()
    assert p["ids"][0] == gym.id and set(p["ids"]) == {gym.id, busy.id, secret.id}
    assert "rehab" not in json.dumps(p)
    assert {i["id"]: i["label"] for i in p["items"]} == {gym.id: "Lifts at the campus gym at 7am",
                                                         busy.id: "Busy early mornings", secret.id: "a private memory"}
    assert mem.get(gym.id).status == "active"  # the preview changed nothing
    assert post(client, f"/memories/{gym.id}/forget", {"expect": [gym.id]}).status_code == 409
    r = post(client, f"/memories/{gym.id}/forget", {"expect": p["ids"]})
    assert r.status_code == 200 and r.json()["deleted"] == p["ids"]
    assert all(mem.get(i).status == "deleted" for i in p["ids"])


# --- 5. recent changes and undo ---

def test_changes_list_and_undo(env):
    client, mem, _, _ = env
    m = add(mem, "Plays bass in a garage band.")
    s = add(mem, SECRET, sensitive=True)
    post(client, f"/memories/{m.id}/forget", {"expect": [m.id]})
    changes = post(client, "/changes")
    assert changes.status_code == 200 and "rehab" not in changes.text
    rows = changes.json()
    assert [(c["op"], c["label"]) for c in rows] == [("delete", "Plays bass in a garage band"),
                                                     ("add", "a private memory"),
                                                     ("add", "Plays bass in a garage band")]
    assert [c["undoable"] for c in rows] == [True, True, False]  # the add depends on the later delete
    assert post(client, f"/changes/{rows[0]['id']}/undo").status_code == 200
    assert mem.get(m.id).status == "active"
    again = post(client, f"/changes/{rows[0]['id']}/undo")
    assert again.status_code == 409 and "already undone" in again.json()["detail"].lower()
    assert post(client, "/changes/9999/undo").status_code == 404
    assert s.id  # untouched


def test_undo_is_refused_after_the_7_day_window(env):
    client, mem, _, _ = env
    m = add(mem, "Plays bass in a garage band.")
    mem.conn.execute("UPDATE memory_log SET at = '2026-01-01T00:00:00+00:00'")
    (row,) = post(client, "/changes").json()
    assert not row["undoable"] and "7 days" in row["why_not"]
    assert post(client, f"/changes/{row['id']}/undo").status_code == 409
    assert mem.get(m.id).status == "active"


# --- sensitive flag, both directions ---

def test_make_sensitive_encrypts_history_drops_vectors_and_leaves_chat(env):
    client, mem, gateway, chat_llm = env
    v1 = add(mem, "Owes Ava $40 from the climbing trip.", type="profile", entities=["Ava"])
    v2 = mem.update(v1.id, "Owes Ava $60 from the climbing trip.", source="stated", actor="user")
    asyncio.run(mem_recaller(mem, gateway).sync())
    assert mem.conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0] == 1
    client.post("/chat", json={"text": "what do I owe Ava?"})
    assert "climbing" in chat_llm.calls[-1][0]["content"]  # recalled into chat while not sensitive

    r = post(client, f"/memories/{v2.id}/sensitive", {"sensitive": True})
    assert r.status_code == 200 and r.json()["held_back"] and r.json()["content"] is None
    dump = raw_dump(mem)  # every version, and the log (quoted: random ciphertext can contain "Ava")
    assert "climbing" not in dump and "Owes Ava" not in dump and '"Ava"' not in dump
    assert mem.conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0] == 0
    sent_before = len(gateway.bodies)
    client.post("/chat", json={"text": "what do I owe Ava?"})
    assert "climbing" not in chat_llm.calls[-1][0]["content"]
    assert "climbing" not in "\n".join(gateway.bodies[sent_before:])
    assert "climbing" not in post(client, "/changes").text
    undo = post(client, f"/changes/{mem.log(1)[0]['id']}/undo")
    assert undo.status_code == 409 and "sensitive switch" in undo.json()["detail"]


def test_make_non_sensitive_needs_explicit_gateway_confirmation(env):
    client, mem, gateway, chat_llm = env
    s = add(mem, SECRET, type="profile", sensitive=True)
    r = post(client, f"/memories/{s.id}/sensitive", {"sensitive": False})
    assert r.status_code == 409 and "sent to the gateway for embedding and in chat" in r.json()["detail"]
    assert mem.get(s.id).status == "active" and mem.get(s.id).sensitive
    asyncio.run(mem_recaller(mem, gateway).sync())
    assert gateway.bodies == []  # nothing left the machine

    r = post(client, f"/memories/{s.id}/sensitive", {"sensitive": False, "confirm_gateway": True})
    assert r.status_code == 200 and r.json()["content"] == SECRET
    asyncio.run(mem_recaller(mem, gateway).sync())
    assert "rehab" in "\n".join(gateway.bodies)  # what he agreed to
    client.post("/chat", json={"text": "how's Theo doing?"})
    assert "rehab" in chat_llm.calls[-1][0]["content"]


# --- no sensitive text in logs ---

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_sensitive_text_never_reaches_server_logs(env, caplog):
    """Runs the real uvicorn server with access logs on and every logger at DEBUG, then reveals and edits."""
    _, mem, _, _ = env
    s = add(mem, SECRET, sensitive=True)
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="trace", access_log=True,
                                           log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=UI) as http:
            r = http.post(f"/memory/api/memories/{s.id}/reveal", json={})
            assert r.status_code == 200 and r.json()["content"] == SECRET
            edit = http.post(f"/memory/api/memories/{s.id}/edit", json={"content": SECRET + " Visits Sundays."})
            assert edit.status_code == 200
            bad = http.post(f"/memory/api/memories/{edit.json()['id']}/edit", json={"content": SECRET * 200})
            assert bad.status_code == 422  # too long: the error response is the client's own text, not logged
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        root.removeHandler(handler)
        root.setLevel(old_level)
    logs = buf.getvalue() + "\n".join(r.getMessage() for r in caplog.records)
    assert "/reveal" in logs  # the access log did run
    assert "rehab" not in logs and "Theo" not in logs and "Sundays" not in logs
