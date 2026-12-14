"""WP6: /metrics, the request ID, JSON logs and the broker in /health."""

import json
import logging
import sys
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from prometheus_client import REGISTRY

from review_service.config import settings
from review_service.consumer import handler, rabbitmq, service
from review_service.observability.logs import JsonFormatter, request_id_var


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_metrics_count_requests_by_route_template(client: TestClient) -> None:
    labels = {"method": "GET", "route": "/api/v1/reviews/{reviewId}", "status": "404"}
    before = sample("http_requests_total", **labels)
    errors_before = sample("http_request_errors_total", **labels)

    client.get(f"/api/v1/reviews/{uuid4()}")
    client.get(f"/api/v1/reviews/{uuid4()}")

    assert sample("http_requests_total", **labels) == before + 2
    assert sample("http_request_errors_total", **labels) == errors_before + 2


def test_metrics_endpoint_exposes_the_three_signals(client: TestClient) -> None:
    client.get("/health")
    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    text = response.text
    assert 'http_requests_total{method="GET",route="/health",status="200"}' in text
    assert "http_request_errors_total" in text
    assert 'http_request_duration_seconds_bucket{le="0.005",method="GET",route="/health"}' in text
    assert "broker_consumer_connected" in text


def test_metrics_endpoint_is_not_in_the_openapi_document(client: TestClient) -> None:
    assert "/metrics" not in client.get("/openapi.json").json()["paths"]


def test_unknown_paths_share_one_series(client: TestClient) -> None:
    labels = {"method": "GET", "route": "unmatched", "status": "404"}
    before = sample("http_requests_total", **labels)

    client.get(f"/nothing/{uuid4()}")

    assert sample("http_requests_total", **labels) == before + 1


def test_request_id_is_made_and_returned(client: TestClient) -> None:
    first = client.get("/health").headers["X-Request-ID"]
    second = client.get("/health").headers["X-Request-ID"]

    assert len(first) == 32 and first != second


def test_callers_request_id_is_kept(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": "gw-123.abc"})

    assert response.headers["X-Request-ID"] == "gw-123.abc"


def test_unsafe_request_id_is_replaced(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Request-ID": 'x" injected\tline'})

    assert response.headers["X-Request-ID"] != 'x" injected\tline'
    assert len(response.headers["X-Request-ID"]) == 32


def test_access_log_line_carries_request_id_and_route(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="review_service.access"):
        client.get(f"/api/v1/reviews/{uuid4()}", headers={"X-Request-ID": "req-42"})

    record = next(r for r in caplog.records if r.name == "review_service.access")
    entry = json.loads(JsonFormatter().format(record))
    assert entry["level"] == "INFO"
    assert entry["http"]["route"] == "/api/v1/reviews/{reviewId}"
    assert entry["http"]["status"] == 404


def test_json_formatter_adds_request_and_trace_ids() -> None:
    record = logging.LogRecord(
        "review_service.test", logging.INFO, __file__, 1, "hi %s", ("x",), None
    )
    token = request_id_var.set("req-1")
    try:
        with trace.get_tracer(__name__).start_as_current_span("test"):
            entry = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)

    assert entry["message"] == "hi x"
    assert entry["logger"] == "review_service.test"
    assert entry["request_id"] == "req-1"
    assert len(entry["trace_id"]) == 32 and len(entry["span_id"]) == 16


def test_json_formatter_includes_exceptions() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())

    entry = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in entry["exception"]
    assert "request_id" not in entry


@pytest.fixture
def consumer_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process runs a consumer (the tests switch it off)."""
    monkeypatch.setattr(settings, "consumer_enabled", True)
    monkeypatch.setattr(settings, "broker_url", "amqp://user:pass@broker.test:5672/")


@pytest.mark.usefixtures("consumer_running")
def test_health_reports_broker_down_but_stays_up(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rabbitmq, "is_connected", lambda: False)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "UP", "checks": {"db": "UP", "broker": "DOWN"}}


@pytest.mark.usefixtures("consumer_running")
def test_health_reports_broker_up(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rabbitmq, "is_connected", lambda: True)

    assert client.get("/health").json()["checks"]["broker"] == "UP"


async def test_consumer_counts_outcomes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def processed(body: bytes) -> handler.Outcome:
        return handler.Outcome.PROCESSED

    async def failing(body: bytes) -> handler.Outcome:
        raise RuntimeError("database down")

    before = sample("broker_messages_total", outcome="PROCESSED")
    failed_before = sample("broker_messages_total", outcome="FAILED")

    monkeypatch.setattr(service, "handle", processed)
    await service.consume(b"{}")
    monkeypatch.setattr(service, "handle", failing)
    with pytest.raises(RuntimeError):
        await service.consume(b"{}")

    assert sample("broker_messages_total", outcome="PROCESSED") == before + 1
    assert sample("broker_messages_total", outcome="FAILED") == failed_before + 1


def test_gateways_correlation_id_becomes_the_request_id(client: TestClient) -> None:
    response = client.get("/health", headers={"X-Correlation-ID": "g4-corr-7"})

    assert response.headers["X-Request-ID"] == "g4-corr-7"
    assert response.headers["X-Correlation-ID"] == "g4-corr-7"


def test_request_id_wins_over_correlation_id(client: TestClient) -> None:
    response = client.get(
        "/health", headers={"X-Request-ID": "req-1", "X-Correlation-ID": "corr-1"}
    )

    assert response.headers["X-Request-ID"] == "req-1"
    assert response.headers["X-Correlation-ID"] == "req-1"
