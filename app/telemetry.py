"""OpenTelemetry tracing: one `nova.turn` trace per message.

Spans go to a local JSON-lines file (free, greppable). Message text is never
put on a span; only lengths, model, tokens and timings.
"""
import json
from pathlib import Path
from typing import Sequence

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult

_provider: TracerProvider | None = None


class JsonlSpanExporter(SpanExporter):
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        with self.path.open("a") as f:
            for s in spans:
                f.write(json.dumps({
                    "trace_id": f"{s.context.trace_id:032x}",
                    "span_id": f"{s.context.span_id:016x}",
                    "parent_id": f"{s.parent.span_id:016x}" if s.parent else None,
                    "name": s.name,
                    "start": s.start_time,
                    "duration_ms": round((s.end_time - s.start_time) / 1e6, 1),
                    "status": s.status.status_code.name,
                    "attributes": dict(s.attributes or {}),
                }) + "\n")
        return SpanExportResult.SUCCESS


def init_tracing(service: str, traces_path: str) -> TracerProvider:
    """Install the global tracer provider once. Safe to call repeatedly."""
    global _provider
    if _provider is None:
        _provider = TracerProvider(resource=Resource.create({"service.name": service}))
        if traces_path:
            _provider.add_span_processor(SimpleSpanProcessor(JsonlSpanExporter(traces_path)))
        trace.set_tracer_provider(_provider)
    return _provider


def tracer() -> trace.Tracer:
    return trace.get_tracer("nova")


def current_trace_id() -> str:
    return f"{trace.get_current_span().get_span_context().trace_id:032x}"
