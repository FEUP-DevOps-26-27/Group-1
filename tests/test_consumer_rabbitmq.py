"""Unit tests of ack-after-commit in the RabbitMQ adapter (a fake delivery, no broker)."""

import pytest

from review_service.consumer.rabbitmq import process_one


class FakeDelivery:
    def __init__(self, body: bytes = b"{}") -> None:
        self.body = body
        self.calls: list[str] = []

    async def ack(self) -> None:
        self.calls.append("ack")

    async def nack(self, *, requeue: bool = True) -> None:
        self.calls.append(f"nack(requeue={requeue})")


async def test_acks_after_handling() -> None:
    delivery = FakeDelivery(b"body")
    handled: list[bytes] = []

    async def handle(body: bytes) -> None:
        assert delivery.calls == [], "acked before the handler finished"
        handled.append(body)

    await process_one(delivery, handle, redelivery_delay=0)

    assert handled == [b"body"]
    assert delivery.calls == ["ack"]


async def test_failure_hands_the_message_back_and_never_acks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    delivery = FakeDelivery()

    async def handle(_: bytes) -> None:
        raise RuntimeError("database is down")

    await process_one(delivery, handle, redelivery_delay=0)

    assert delivery.calls == ["nack(requeue=True)"]
    assert "database is down" in caplog.text
