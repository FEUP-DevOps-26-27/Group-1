"""Unit tests of the RabbitMQ adapter: ack after commit, and declaring the queue the way G4's
rules allow (fakes, no broker)."""

import pytest
from aio_pika.exceptions import ChannelNotFoundEntity

from review_service.consumer.messages import ROUTING_KEYS
from review_service.consumer.rabbitmq import declare, process_one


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


# ---- Declaring the queue (G4's broker rules) ----------------------------------------------------


class FakeQueue:
    def __init__(self) -> None:
        self.bindings: list[tuple[object, str]] = []

    async def bind(self, exchange: object, *, routing_key: str) -> None:
        self.bindings.append((exchange, routing_key))


class FakeChannel:
    def __init__(self, exchange_exists: bool = True) -> None:
        self.exchange_exists = exchange_exists
        self.queue = FakeQueue()
        self.calls: list[tuple[object, ...]] = []

    async def get_exchange(self, name: str, *, ensure: bool) -> str:
        self.calls.append(("check exchange", name, ensure))
        if not self.exchange_exists:
            raise ChannelNotFoundEntity(f"NOT_FOUND - no exchange '{name}'")
        return name

    async def declare_exchange(self, *_: object, **__: object) -> None:
        raise AssertionError("G4: never declare another group's exchange")

    async def declare_queue(self, name: str, *, durable: bool) -> FakeQueue:
        self.calls.append(("declare queue", name, durable))
        return self.queue


async def test_checks_g2s_exchange_and_binds_our_durable_queue() -> None:
    channel = FakeChannel()

    queue = await declare(channel, "events", "g1.reviews")  # type: ignore[arg-type]

    assert channel.calls == [
        ("check exchange", "events", True),
        ("declare queue", "g1.reviews", True),
    ]
    assert queue is channel.queue
    assert channel.queue.bindings == [("events", key) for key in ROUTING_KEYS]


async def test_a_missing_exchange_is_reported_and_nothing_is_declared(
    caplog: pytest.LogCaptureFixture,
) -> None:
    channel = FakeChannel(exchange_exists=False)

    with pytest.raises(ChannelNotFoundEntity):
        await declare(channel, "events", "g1.reviews")  # type: ignore[arg-type]

    assert channel.calls == [("check exchange", "events", True)]
    assert "G2's exchange 'events' doesn't exist yet" in caplog.text
