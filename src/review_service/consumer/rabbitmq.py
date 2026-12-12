"""RabbitMQ adapter (aio-pika): the only module that knows which broker we use.

Follows G4's broker rules (their integration doc): each group publishes only to its own exchange,
and the routing key is the message type. A consumer doesn't declare other groups' exchanges, it
only checks that they exist. It declares its own durable queues, named with its prefix (ours is
`g1.`, user `g1-reviews`), binds them to any exchange, and acks after handling.

G2 creates its exchange, `events`, when it starts. Until then the check fails, and the consumer
logs an error and tries again (service.py). RabbitMQ drops messages that match no queue, so our
queue must be bound before G2 publishes. Once it exists it is durable: messages wait there while
the consumer is down.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractQueue
from aio_pika.exceptions import ChannelNotFoundEntity, ChannelPreconditionFailed
from aiormq.exceptions import ChannelAccessRefused

from review_service.consumer.messages import ROUTING_KEYS

log = logging.getLogger(__name__)

PREFETCH = 10  # unacked messages the broker hands us at a time
REDELIVERY_DELAY = 5.0  # seconds to wait before handing back a message we failed to handle

Handle = Callable[[bytes], Awaitable[object]]
# WP4: stores a message that failed (message_retries, later dead_letter_messages). See dlq.py.
OnFailure = Callable[[bytes, Exception], Awaitable[object]]


class Delivery(Protocol):
    """The part of aio-pika's IncomingMessage we use (lets tests pass a fake)."""

    body: bytes

    async def ack(self) -> None: ...

    async def nack(self, *, requeue: bool = True) -> None: ...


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
    """
    try:
        await handle(message.body)
    except Exception as exc:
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


async def declare(channel: AbstractChannel, exchange_name: str, queue_name: str) -> AbstractQueue:
    """Check that G2's exchange exists, declare our queue and bind it. Safe to repeat."""
    try:
        exchange = await channel.get_exchange(exchange_name, ensure=True)  # never creates it
    except ChannelNotFoundEntity:
        log.error(
            "G2's exchange %r doesn't exist yet: G2 creates it when it starts. Locally, `make up` "
            "creates it.",
            exchange_name,
        )
        raise
    try:
        queue = await channel.declare_queue(queue_name, durable=True)
    except ChannelPreconditionFailed:
        log.error(
            "Queue %r already exists with different settings: it must be durable, with no extra "
            "arguments.",
            queue_name,
        )
        raise
    except ChannelAccessRefused:
        log.error(
            "Our broker user may not declare queue %r. G4 lets each group declare only queues "
            "named with its prefix: ours is `g1.` (BROKER_QUEUE).",
            queue_name,
        )
        raise
    for routing_key in ROUTING_KEYS:
        await queue.bind(exchange, routing_key=routing_key)
    return queue


async def run(
    url: str,
    exchange_name: str,
    queue_name: str,
    handle: Handle,
    on_failure: OnFailure | None = None,
) -> None:
    """Consume forever, one message at a time. Reconnects (and re-declares) if the link drops."""
    connection = await aio_pika.connect_robust(url)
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
