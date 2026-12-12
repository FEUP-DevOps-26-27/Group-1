"""RabbitMQ adapter (aio-pika): the only module that knows which broker we use.

Follows the cross-group broker rule: each publisher owns a durable topic exchange named after
itself, the routing key is the message type, and each consumer declares that exchange itself (same
settings), declares its own durable queue, binds it by routing key, and acks after handling.

RabbitMQ drops messages that match no queue, so the queue must be bound before G2 publishes.
Once it exists it is durable: messages wait there while this worker is down.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractQueue
from aio_pika.exceptions import ChannelPreconditionFailed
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
    """Declare G2's exchange and our queue, and bind them. Safe to repeat."""
    try:
        exchange = await channel.declare_exchange(
            exchange_name, aio_pika.ExchangeType.TOPIC, durable=True
        )
        queue = await channel.declare_queue(queue_name, durable=True)
    except ChannelPreconditionFailed:
        log.error(
            "Exchange %r or queue %r already exists with different settings. The broker rule "
            "says both are durable, the exchange of type topic, with no extra arguments.",
            exchange_name,
            queue_name,
        )
        raise
    except ChannelAccessRefused:
        log.error(
            "Our broker user may not declare exchange %r or queue %r. The broker rule has each "
            "consumer declare the publisher's exchange, so G4 must grant our user 'configure' on "
            "both (and 'read' on the exchange, to bind).",
            exchange_name,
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
