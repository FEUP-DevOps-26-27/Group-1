"""Observability (WP6): JSON logs with a request ID, Prometheus metrics and OpenTelemetry tracing.

- logs.py     every log line is one JSON object, with the request's `request_id` and `trace_id`
- metrics.py  /metrics for Prometheus: request count, errors, latency histogram, broker state
- tracing.py  spans for each request, SQL query and Tickets call, exported over OTLP (Jaeger)
- middleware  the request ID, the metrics and one access log line per request
"""

from review_service.observability.logs import configure_logging, request_id_var
from review_service.observability.middleware import install
from review_service.observability.tracing import configure_tracing, shutdown_tracing

__all__ = [
    "configure_logging",
    "configure_tracing",
    "install",
    "request_id_var",
    "shutdown_tracing",
]
