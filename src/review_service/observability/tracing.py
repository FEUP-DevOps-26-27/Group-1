"""OpenTelemetry tracing: a span for each request (FastAPI), SQL query (SQLAlchemy) and call to
Tickets (httpx), which also carries the trace on to G3 in the `traceparent` header.

Spans are exported over OTLP/HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set (compose.yaml points it at
Jaeger: http://localhost:16686). Without it they are still made, so the logs carry a trace_id, but
go nowhere. OTEL_SERVICE_NAME names the service in Jaeger (default `review-service`).
"""

import logging
import os

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from sqlalchemy.ext.asyncio import AsyncEngine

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


def shutdown_tracing() -> None:
    """Send the spans still buffered, at shutdown."""
    if _provider is not None:
        _provider.shutdown()
