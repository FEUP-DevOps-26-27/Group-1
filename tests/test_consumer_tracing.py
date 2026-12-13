"""#33: the consumer continues the publisher's trace from the W3C `traceparent` header."""

from collections.abc import Iterator

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

import review_service.main  # noqa: F401  (installs the tracer provider, as in production)
from review_service.consumer.rabbitmq import Unprocessable, process_one
from review_service.observability.logs import request_id_var

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT_SPAN_ID = "00f067aa0ba902b7"


class FakeDelivery:
    def __init__(self, headers: dict[str, object] | None = None) -> None:
        self.body = b"{}"
        self.headers = headers or {}
        self.routing_key = "EventCompleted"
        self.message_id = "msg-1"
        self.calls: list[str] = []

    async def ack(self) -> None:
        self.calls.append("ack")

    async def nack(self, *, requeue: bool = True) -> None:
        self.calls.append("nack")

    async def reject(self, *, requeue: bool = False) -> None:
        self.calls.append("reject")


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    provider = trace.get_tracer_provider()
    assert isinstance(provider, TracerProvider)
    exporter = InMemorySpanExporter()
    processor = SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    yield exporter
    processor.shutdown()


async def test_span_continues_the_publishers_trace(spans: InMemorySpanExporter) -> None:
    seen: list[str | None] = []

    async def handle(body: bytes) -> None:
        seen.append(request_id_var.get())

    delivery = FakeDelivery({"traceparent": f"00-{TRACE_ID}-{PARENT_SPAN_ID}-01".encode()})
    await process_one(delivery, handle, redelivery_delay=0)

    (span,) = spans.get_finished_spans()
    assert format(span.context.trace_id, "032x") == TRACE_ID
    assert span.parent is not None and format(span.parent.span_id, "016x") == PARENT_SPAN_ID
    assert span.kind is SpanKind.CONSUMER
    assert span.name == "EventCompleted process"
    assert span.attributes["messaging.message.id"] == "msg-1"
    assert seen == ["msg-1"]  # the logs written meanwhile carry the message's ID
    assert delivery.calls == ["ack"]


async def test_without_traceparent_a_new_trace_starts(spans: InMemorySpanExporter) -> None:
    async def handle(body: bytes) -> None:
        pass

    await process_one(FakeDelivery(), handle, redelivery_delay=0)

    (span,) = spans.get_finished_spans()
    assert span.parent is None


async def test_rejected_message_marks_the_span_failed(spans: InMemorySpanExporter) -> None:
    async def handle(body: bytes) -> None:
        raise Unprocessable("invalid message")

    delivery = FakeDelivery()
    await process_one(delivery, handle, redelivery_delay=0)

    (span,) = spans.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert delivery.calls == ["reject"]
