"""Tracing. Every conversation turn, model call, tool call and rule decision is a span.

Spans always go to a local JSON-lines file (spans/<service>.jsonl), which the report and dashboard read. If an
OTLP endpoint is set (PHOENIX_COLLECTOR_ENDPOINT or OTEL_EXPORTER_OTLP_ENDPOINT), they also go there, so Arize
Phoenix shows the same traces. Attribute names follow OpenInference, which Phoenix understands.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult

from .config import S

_tracer = trace.get_tracer("unattended")
_lock = threading.Lock()
_ready = False


class JsonlExporter(SpanExporter):
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, "a", buffering=1)

    def export(self, spans):
        with _lock:
            for s in spans:
                ctx = s.get_span_context()
                self.f.write(json.dumps({
                    "name": s.name, "trace": f"{ctx.trace_id:032x}", "span": f"{ctx.span_id:016x}",
                    "parent": f"{s.parent.span_id:016x}" if s.parent else None,
                    "start_ns": s.start_time, "end_ns": s.end_time, "ms": round((s.end_time - s.start_time) / 1e6, 2),
                    "status": s.status.status_code.name, "attrs": dict(s.attributes or {}),
                    "service": s.resource.attributes.get("service.name"),
                }, default=str) + "\n")  # fmt: skip
        return SpanExportResult.SUCCESS

    def shutdown(self):
        self.f.close()


def setup(service: str) -> None:
    global _ready, _tracer
    if _ready or os.environ.get("UA_TRACE") == "off":
        return
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(BatchSpanProcessor(JsonlExporter(Path(S.spans_dir) / f"{service}.jsonl")))
    endpoint = os.environ.get("PHOENIX_COLLECTOR_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces")))
    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer("unattended")
    _ready = True


def flush() -> None:
    p = trace.get_tracer_provider()
    if hasattr(p, "force_flush"):
        p.force_flush()


@contextlib.contextmanager
def span(name: str, attrs: dict | None = None, kind: str = "CHAIN"):
    with _tracer.start_as_current_span(name) as s:
        s.set_attribute("openinference.span.kind", kind)
        for k, v in (attrs or {}).items():
            if v is not None:
                s.set_attribute(k, v if isinstance(v, str | int | float | bool) else json.dumps(v, default=str))
        yield s


def traceparent() -> str:
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return ""
    return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-01"
