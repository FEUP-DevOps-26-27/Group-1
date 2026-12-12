"""Unit tests of ack-after-commit in the RabbitMQ adapter (a fake delivery, no broker)."""

import pytest

from review_service.consumer.rabbitmq import Unprocessable, declare, process_one


class FakeDelivery:
    def __init__(self, body: bytes = b"{}") -> None:
        self.body = body
        self.calls: list[str] = []

    async def ack(self) -> None:
        self.calls.append("ack")

    async def nack(self, *, requeue: bool = True) -> None:
        self.calls.append(f"nack(requeue={requeue})")

    async def reject(self, *, requeue: bool = False) -> None:
        self.calls.append(f"reject(requeue={requeue})")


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


async def test_an_unprocessable_message_is_rejected_to_the_dead_letter_queue() -> None:
    delivery = FakeDelivery()

    async def handle(_: bytes) -> None:
        raise Unprocessable("invalid message")

    await process_one(delivery, handle, redelivery_delay=0, on_failure=None)

    assert delivery.calls == ["reject(requeue=False)"]


class FakeQueue:
    def __init__(self, name: str, arguments: dict | None) -> None:
        self.name = name
        self.arguments = arguments
        self.bindings: list[tuple[str, str]] = []

    async def bind(self, exchange: FakeExchange, routing_key: str) -> None:
        self.bindings.append((exchange.name, routing_key))


class FakeExchange:
    def __init__(self, name: str) -> None:
        self.name = name


class FakeChannel:
    """Only what G4's rules allow: passive exchange checks and our own queues (no
    declare_exchange, so declaring someone's exchange fails the test)."""

    def __init__(self) -> None:
        self.queues: dict[str, FakeQueue] = {}

    async def get_exchange(self, name: str, *, ensure: bool) -> FakeExchange:
        assert ensure, "exchanges must be checked passively"
        return FakeExchange(name)

    async def declare_queue(
        self, name: str, *, durable: bool, arguments: dict | None = None
    ) -> FakeQueue:
        assert durable
        self.queues[name] = FakeQueue(name, arguments)
        return self.queues[name]


async def test_declare_follows_g4s_broker_rules() -> None:
    channel = FakeChannel()

    queue = await declare(channel, "events", "g1.events")  # type: ignore[arg-type]

    assert queue.arguments == {
        "x-dead-letter-exchange": "g1.dlx",
        "x-dead-letter-routing-key": "g1.events",
    }
    assert sorted(queue.bindings) == [("events", "EventCancelled"), ("events", "EventCompleted")]
    assert channel.queues["g1.events.dlq"].bindings == [("g1.dlx", "g1.events")]
