"""RabbitMQ adapter (aio-pika): the only module that knows which broker we use.

Follows G4's broker rules (integration guide, 11 Dec): every exchange belongs to the group that
publishes to it, so G2's is only checked (passive), never declared; our queues are named `g1.*`,
durable, and dead-letter to G4's `g1.dlx`, which routes to `<queue>.dlq`; the routing key is the
message type; we ack only after handling, and reject what can never be handled, so it goes to the
dead-letter queue.

RabbitMQ drops messages that match no queue, so the queue must be bound before G2 publishes.
Once it exists it is durable: messages wait there while this worker is down.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractQueue, AbstractRobustConnection
from aio_pika.exceptions import ChannelNotFoundEntity, ChannelPreconditionFailed
from aiormq.exceptions import ChannelAccessRefused

from review_service.consumer.messages import ROUTING_KEYS
from review_service.observability.tracing import consume_span, mark_failed

log = logging.getLogger(__name__)

PREFETCH = 10  # unacked messages the broker hands us at a time
REDELIVERY_DELAY = 5.0  # seconds to wait before handing back a message we failed to handle
DEAD_LETTER_EXCHANGE = "g1.dlx"  # created by G4; direct, routes by the queue's name

Handle = Callable[[bytes], Awaitable[object]]
# WP4: stores a message that failed (message_retries, later dead_letter_messages). See dlq.py.
OnFailure = Callable[[bytes, Exception], Awaitable[object]]


class Unprocessable(Exception):
    """Raised by a handler for a message that can never be handled (say, invalid). The broker
    moves it to our dead-letter queue instead of redelivering it."""


class Delivery(Protocol):
    """The part of aio-pika's IncomingMessage we use (lets tests pass a fake)."""

    body: bytes

    async def ack(self) -> None: ...

    async def nack(self, *, requeue: bool = True) -> None: ...

    async def reject(self, *, requeue: bool = False) -> None: ...


async def process_one(
    message: Delivery,
    handle: Handle,
    redelivery_delay: float = REDELIVERY_DELAY,
    on_failure: OnFailure | None = None,
) -> None:
    """Handle one delivery and ack it only after `handle` has committed.

    If handling fails and `on_failure` is given, the failure is stored for a retry and the message
    is acked: from then on the retry table owns it, so the broker doesn't redeliver it forever. If
    storing it fails too (say the database is down), or there is no `on_failure`, the message goes
    back to the broker, which is the safe fallback.

    Handling runs in a span that continues the publisher's trace (its `traceparent` header).
    """
    with consume_span(
        getattr(message, "headers", None),
        routing_key=getattr(message, "routing_key", None),
        message_id=getattr(message, "message_id", None),
    ):
        await _process(message, handle, redelivery_delay, on_failure)


async def _process(
    message: Delivery,
    handle: Handle,
    redelivery_delay: float,
    on_failure: OnFailure | None,
) -> None:
    try:
        await handle(message.body)
    except Unprocessable as exc:
        mark_failed(exc)
        log.warning("Rejected to the dead-letter queue: %s", exc)
        await message.reject(requeue=False)
        return
    except Exception as exc:
        mark_failed(exc)
        log.exception("Failed to handle a message")
        if on_failure is not None:
            try:
                await on_failure(message.body, exc)
            except Exception:
                log.exception("Could not store the failed message")
            else:
                await message.ack()
                return
        log.warning("Handing the message back to the broker")
        await asyncio.sleep(redelivery_delay)  # don't spin while e.g. the database is down
        await message.nack(requeue=True)
        return
    await message.ack()


async def declare(
    channel: AbstractChannel,
    exchange_name: str,
    queue_name: str,
    routing_keys: tuple[str, ...] = ROUTING_KEYS,
) -> AbstractQueue:
    """Check G2's exchange, declare our queue and its dead-letter queue, and bind them.

    Safe to repeat. G4 creates the exchanges (G2's and our `g1.dlx`); we never declare them.
    Binds `routing_keys`, by default G2's two message types.
    """
    try:
        exchange = await channel.get_exchange(exchange_name, ensure=True)  # passive: must exist
        dead_letter_exchange = await channel.get_exchange(DEAD_LETTER_EXCHANGE, ensure=True)
    except ChannelNotFoundEntity:
        log.error(
            "Exchange %r or %r does not exist. G4 creates every group's exchange on the broker; "
            "ask them, or check BROKER_EXCHANGE.",
            exchange_name,
            DEAD_LETTER_EXCHANGE,
        )
        raise
    try:
        dead_letters = await channel.declare_queue(f"{queue_name}.dlq", durable=True)
        queue = await channel.declare_queue(
            queue_name,
            durable=True,
            arguments={
                "x-dead-letter-exchange": DEAD_LETTER_EXCHANGE,
                "x-dead-letter-routing-key": queue_name,
            },
        )
    except ChannelPreconditionFailed:
        log.error(
            "Queue %r already exists with other settings (from before G4's dead-letter rule). "
            "Delete it on the broker; it is declared again on the next start.",
            queue_name,
        )
        raise
    except ChannelAccessRefused:
        log.error(
            "Our broker user may not declare queue %r. G4 only lets us declare queues named g1.*; "
            "check BROKER_QUEUE.",
            queue_name,
        )
        raise
    await dead_letters.bind(dead_letter_exchange, routing_key=queue_name)
    for routing_key in routing_keys:
        await queue.bind(exchange, routing_key=routing_key)
    return queue


# The consumer's connection while `run` is running, for /health and the metrics. A robust
# connection reconnects by itself; `connected` is set only while it is up.
current_connection: AbstractRobustConnection | None = None


def is_connected() -> bool:
    return current_connection is not None and current_connection.connected.is_set()


async def run(
    url: str,
    exchange_name: str,
    queue_name: str,
    handle: Handle,
    on_failure: OnFailure | None = None,
) -> None:
    """Consume forever, one message at a time. Reconnects (and re-declares) if the link drops."""
    global current_connection
    connection = await aio_pika.connect_robust(url)
    current_connection = connection
    async with connection:
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=PREFETCH)
        queue = await declare(channel, exchange_name, queue_name)
        log.info(
            "Consuming %s from exchange %r through queue %r",
            ", ".join(ROUTING_KEYS),
            exchange_name,
            queue_name,
        )
        async with queue.iterator() as deliveries:
            async for delivery in deliveries:
                await process_one(delivery, handle, on_failure=on_failure)
