"""Tracing and metrics, on OpenTelemetry.

One request is one trace: the chat event, the queue, each model call, each decision of the
token service, each call to a connector, the human approval and the delivery of the answer.
Processes are joined by W3C trace context: stored in ``runs.trace_context`` across the queue,
sent as the ``traceparent`` header to the token service, and carried to connectors by the MCP
SDK itself. FastAPI and the MCP SDK emit their own server spans; this module adds the rest.

Spans carry identifiers, action names, decisions and token counts. They never carry message
text, tool arguments, tool results or a person's name: that content belongs to the source
systems and the audit log holds who did what.

Nothing is exported unless ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, so tests and a bare
checkout run with the no-op API.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from opentelemetry import metrics, propagate, trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

tracer = trace.get_tracer("coworkers")
meter = metrics.get_meter("coworkers")

runs = meter.create_counter("coworkers.runs", description="Runs finished, by agent and outcome")
run_duration = meter.create_histogram(
    "coworkers.run.duration", unit="s", description="Time a worker spent on a run"
)
queue_wait = meter.create_histogram(
    "coworkers.queue.wait", unit="s", description="Time a run waited before a worker took it"
)
tokens = meter.create_histogram(
    "gen_ai.client.token.usage", unit="{token}", description="Model tokens, by type and model"
)
decisions = meter.create_counter(
    "coworkers.decisions", description="Policy decisions, by action and effect"
)
results_cleared = meter.create_counter(
    "coworkers.context.results_cleared",
    description="Results cleared from a conversation to keep a model call within its budget",
)


def setup(service: str) -> None:
    """Export traces and metrics for this process, if a collector is configured."""
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    resource = Resource.create({"service.name": f"coworkers-{service}"})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    reader = PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=10_000)
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[reader]))


def carrier() -> dict[str, str]:
    """The current trace context, to store with a run or send as HTTP headers."""
    out: dict[str, str] = {}
    propagate.inject(out)
    return out


def context_from(source: Mapping[str, Any] | None) -> Context:
    """The trace context a carrier (stored with a run, or HTTP headers) refers to."""
    return propagate.extract(dict(source or {}))


def trace_id(source: Mapping[str, Any] | None) -> str | None:
    """Trace id of a stored carrier, for linking a run to its trace."""
    span_context = trace.get_current_span(context_from(source)).get_span_context()
    return format(span_context.trace_id, "032x") if span_context.is_valid else None


def untraced(scope: Mapping[str, Any]) -> bool:
    """True for an HTTP request that is not part of a run (health checks, console pages).

    Given to FastAPI's built-in telemetry as its ``exclude`` rule, so every trace in the
    backend is a run.
    """
    return not any(name == b"traceparent" for name, _ in scope.get("headers", ()))
