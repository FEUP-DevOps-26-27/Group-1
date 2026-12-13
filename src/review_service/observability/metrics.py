"""Prometheus metrics, served at /metrics (not through the Gateway, not in the OpenAPI document).

The `route` label is the route's template (`/api/v1/reviews/{reviewId}`), never the raw path, so
the number of series stays small. The Grafana dashboard in observability/grafana/ reads these.
"""

from collections.abc import Callable

from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests answered, by method, route and status code",
    ["method", "route", "status"],
)
ERRORS = Counter(
    "http_request_errors_total",
    "HTTP requests answered with a 4xx or 5xx status, by method, route and status code",
    ["method", "route", "status"],
)
LATENCY = Histogram(
    "http_request_duration_seconds",
    "Time to answer an HTTP request, by method and route",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
IN_PROGRESS = Gauge("http_requests_in_progress", "HTTP requests being answered right now")
BROKER_MESSAGES = Counter(
    "broker_messages_total",
    "Broker messages handled by the consumer, by outcome (PROCESSED, DUPLICATE, IGNORED, FAILED)",
    ["outcome"],
)
BROKER_CONNECTED = Gauge(
    "broker_consumer_connected", "1 while the broker consumer is connected to RabbitMQ, else 0"
)


def observe_request(method: str, route: str, status: int, seconds: float) -> None:
    REQUESTS.labels(method, route, str(status)).inc()
    if status >= 400:
        ERRORS.labels(method, route, str(status)).inc()
    LATENCY.labels(method, route).observe(seconds)


def track_broker(is_connected: Callable[[], bool]) -> None:
    """Read the consumer's connection state at each scrape."""
    BROKER_CONNECTED.set_function(lambda: 1.0 if is_connected() else 0.0)


router = APIRouter()


@router.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    """The metrics in Prometheus' text format."""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
