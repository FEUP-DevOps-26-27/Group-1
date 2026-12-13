"""OpenTelemetry tracing: a span for each request (FastAPI), SQL query (SQLAlchemy) and call to
Tickets (httpx), which also carries the trace on to G3 in the `traceparent` header.

Spans are exported over OTLP/HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set (compose.yaml points it at
Jaeger: http://localhost:16686). Without it they are still made, so the logs carry a trace_id, but
go nowhere. OTEL_SERVICE_NAME names the service in Jaeger (default `review-service`).
"""

import logging
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from fastapi import FastAPI
from opentelemetry import propagate, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from sqlalchemy.ext.asyncio import AsyncEngine

from review_service.observability.logs import request_id_var

log = logging.getLogger(__name__)

_provider: TracerProvider | None = None


def configure_tracing(app: FastAPI, engine: AsyncEngine) -> None:
    global _provider
    if _provider is not None:
        return
    name = os.environ.get("OTEL_SERVICE_NAME", "review-service")
    _provider = TracerProvider(resource=Resource.create({SERVICE_NAME: name}))
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        _provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        log.info("Exporting traces to %s", os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"])
    trace.set_tracer_provider(_provider)

    # /health and /metrics are polled all the time (Render, keep-alive, Prometheus): no spans.
    FastAPIInstrumentor.instrument_app(
        app, tracer_provider=_provider, excluded_urls="/health,/metrics"
    )
    # The instrumentation declares support up to SQLAlchemy 2.0; it works with 2.1's engine events.
    SQLAlchemyInstrumentor().instrument(
        engine=engine.sync_engine, tracer_provider=_provider, skip_dep_check=True
    )
    HTTPXClientInstrumentor().instrument(tracer_provider=_provider)


@contextmanager
def consume_span(
    headers: Mapping[str, object] | None,
    routing_key: str | None = None,
    message_id: str | None = None,
) -> Iterator[Span]:
    """A span for handling one broker message, continuing the publisher's trace.

    G2 sends a W3C `traceparent` header with each message: the span becomes a child of G2's, so one
    trace in Jaeger shows the Event ending at G2 and us storing it (and every SQL query under it).
    Without the header the span starts a new trace. The message's ID stands in for a request ID in
    the logs written meanwhile.
    """
    carrier = {
        key: value.decode() if isinstance(value, bytes) else str(value)
        for key, value in (headers or {}).items()
        if value is not None
    }
    attributes = {"messaging.system": "rabbitmq", "messaging.operation.type": "process"}
    if routing_key:
        attributes["messaging.rabbitmq.destination.routing_key"] = routing_key
    if message_id:
        attributes["messaging.message.id"] = message_id
    tracer = trace.get_tracer("review_service.consumer")
    token = request_id_var.set(message_id)
    try:
        with tracer.start_as_current_span(
            f"{routing_key or 'message'} process",
            context=propagate.extract(carrier),
            kind=SpanKind.CONSUMER,
            attributes=attributes,
        ) as span:
            yield span
    finally:
        request_id_var.reset(token)


def mark_failed(exc: BaseException) -> None:
    """Record a handling failure on the current span, so it shows red in Jaeger."""
    span = trace.get_current_span()
    span.record_exception(exc)
    span.set_status(Status(StatusCode.ERROR, str(exc)))


def shutdown_tracing() -> None:
    """Send the spans still buffered, at shutdown."""
    if _provider is not None:
        _provider.shutdown()
