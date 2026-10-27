import json

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import telemetry
from app.main import app, get_llm, get_store
from app.store import Store
from tests.test_chat import FakeLLM

exporter = InMemorySpanExporter()
telemetry._provider.add_span_processor(SimpleSpanProcessor(exporter))


@pytest.fixture
def client():
    exporter.clear()
    store, llm = Store(":memory:"), FakeLLM()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_llm] = lambda: llm
    yield TestClient(app), store, llm
    app.dependency_overrides.clear()


def test_one_trace_per_turn_with_child_spans(client):
    c, store, _ = client
    r = c.post("/chat", json={"text": "secret plans"})
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert {"nova.turn", "context.build", "llm.chat"} <= set(spans)  # FastAPI adds its own HTTP spans
    trace_ids = {s.context.trace_id for s in spans.values()}
    assert len(trace_ids) == 1
    assert r.json()["trace_id"] == f"{trace_ids.pop():032x}"
    assert spans["context.build"].parent.span_id == spans["nova.turn"].context.span_id
    assert spans["llm.chat"].attributes["gen_ai.usage.output_tokens"] == 2
    assert {m["trace_id"] for m in store.recent()} == {r.json()["trace_id"]}


def test_message_text_never_on_spans(client):
    client[0].post("/chat", json={"text": "secret plans"})
    for s in exporter.get_finished_spans():
        assert "secret plans" not in json.dumps(dict(s.attributes or {}))


def test_llm_failure_marks_span_error(client):
    c, _, llm = client
    llm.error = "down"
    c.post("/chat", json={"text": "hi"})
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert spans["llm.chat"].status.status_code.name == "ERROR"
    assert spans["nova.turn"].status.status_code.name == "ERROR"


def test_jsonl_exporter_writes_lines(tmp_path):
    from opentelemetry.sdk.trace import TracerProvider
    path = tmp_path / "t.jsonl"
    p = TracerProvider()
    p.add_span_processor(SimpleSpanProcessor(telemetry.JsonlSpanExporter(path)))
    with p.get_tracer("t").start_as_current_span("nova.turn", attributes={"nova.channel": "web"}):
        pass
    line = json.loads(path.read_text())
    assert line["name"] == "nova.turn" and line["attributes"] == {"nova.channel": "web"}
