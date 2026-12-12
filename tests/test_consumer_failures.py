"""The consumer stores a failed message for a retry and acks it (WP4 hook in `process_one`)."""

from review_service.consumer.rabbitmq import process_one


class FakeDelivery:
    def __init__(self, body: bytes = b"{}") -> None:
        self.body = body
        self.calls: list[str] = []

    async def ack(self) -> None:
        self.calls.append("ack")

    async def nack(self, *, requeue: bool = True) -> None:
        self.calls.append(f"nack(requeue={requeue})")


async def failing(_: bytes) -> None:
    raise RuntimeError("database is down")


async def test_a_failed_message_is_stored_then_acked() -> None:
    delivery = FakeDelivery(b"body")
    stored: list[tuple[bytes, Exception]] = []

    async def on_failure(body: bytes, exc: Exception) -> None:
        assert delivery.calls == [], "acked before the failure was stored"
        stored.append((body, exc))

    await process_one(delivery, failing, redelivery_delay=0, on_failure=on_failure)

    assert [(body, str(exc)) for body, exc in stored] == [(b"body", "database is down")]
    assert delivery.calls == ["ack"]  # the retry table owns it now: no redelivery


async def test_if_the_failure_cannot_be_stored_the_message_goes_back_to_the_broker() -> None:
    delivery = FakeDelivery()

    async def on_failure(_: bytes, __: Exception) -> None:
        raise ConnectionError("the database is down too")

    await process_one(delivery, failing, redelivery_delay=0, on_failure=on_failure)

    assert delivery.calls == ["nack(requeue=True)"]


async def test_a_message_that_works_is_not_stored() -> None:
    delivery = FakeDelivery()
    stored: list[bytes] = []

    async def handle(_: bytes) -> None: ...

    async def on_failure(body: bytes, _: Exception) -> None:
        stored.append(body)

    await process_one(delivery, handle, redelivery_delay=0, on_failure=on_failure)

    assert stored == []
    assert delivery.calls == ["ack"]
