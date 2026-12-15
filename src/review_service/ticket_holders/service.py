"""Consuming G3's ticket messages, inside the API process (main.py), next to WP3's consumer.

Our own durable queue, TICKETS_QUEUE (`g1.tickets`), is bound to G3's exchange, TICKETS_EXCHANGE
(`ticketing.events`), for TicketsIssued and TicketsCancelled, through WP3's adapter
(consumer/rabbitmq.py): same G4 rules, same dead-letter queue setup, same ack after commit. It
uses the same BROKER_URL and CONSUMER_ENABLED, so one switch turns all consuming on or off.

Its own connection: /health reports WP3's. A message that fails (say the database is down) gets
WP4's treatment, like G2's: stored, retried with backoff and, after RETRY_MAX_ATTEMPTS attempts,
dead-lettered for an admin (dlq.py; its retry loop is started with WP3's consumer, and runs
these messages through ticket_holders/handler.py by their type, see routing.py). If even storing
the failure fails, the message goes back to the broker and comes again 5 s later. An invalid one
goes to `g1.tickets.dlq`.
"""

import asyncio
import logging
from functools import partial
from urllib.parse import urlsplit

import aio_pika
from aio_pika.exceptions import ChannelNotFoundEntity, ChannelPreconditionFailed
from aiormq.exceptions import ChannelAccessRefused

from review_service import dlq
from review_service.config import settings
from review_service.consumer import rabbitmq
from review_service.db import SessionLocal
from review_service.ticket_holders import handler
from review_service.ticket_holders.messages import ROUTING_KEYS, InvalidMessage

log = logging.getLogger("review_service.ticket_holders")

RESTART_DELAY = 10.0  # seconds to wait before starting a consumer that stopped


async def consume(body: bytes) -> None:
    """`handler.handle`, for a message from the broker: an invalid one is dead-lettered."""
    try:
        await handler.handle(body, SessionLocal)
    except InvalidMessage as exc:
        raise rabbitmq.Unprocessable(f"invalid ticket message: {exc}") from exc


async def process(delivery: rabbitmq.Delivery) -> None:
    """Handle one delivery. A failure goes to WP4's retries (dlq.capture_failure)."""
    await rabbitmq.process_one(
        delivery, consume, on_failure=partial(dlq.capture_failure, sessions=SessionLocal)
    )


async def run(broker_url: str) -> None:
    """Consume until cancelled, or until the broker connection fails."""
    url = urlsplit(broker_url)
    log.info("Connecting to RabbitMQ at %s:%s for G3's tickets", url.hostname, url.port)
    connection = await aio_pika.connect_robust(broker_url)
    async with connection:
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=rabbitmq.PREFETCH)
        try:
            queue = await rabbitmq.declare(
                channel, settings.tickets_exchange, settings.tickets_queue, ROUTING_KEYS
            )
        except ChannelNotFoundEntity, ChannelPreconditionFailed, ChannelAccessRefused:
            log.error(
                "Could not set up queue %r on exchange %r for G3's tickets: check "
                "TICKETS_EXCHANGE and TICKETS_QUEUE (the error above names BROKER_* settings, "
                "which are the G2 consumer's)",
                settings.tickets_queue,
                settings.tickets_exchange,
            )
            raise
        log.info(
            "Consuming %s from exchange %r through queue %r",
            ", ".join(ROUTING_KEYS),
            settings.tickets_exchange,
            settings.tickets_queue,
        )
        async with queue.iterator() as deliveries:
            async for delivery in deliveries:
                await process(delivery)


async def run_forever(broker_url: str, restart_delay: float = RESTART_DELAY) -> None:
    """`run`, started again `restart_delay` seconds after each stop, until cancelled."""
    while True:
        try:
            await run(broker_url)
        except Exception:
            log.exception(
                "The tickets consumer stopped; starting it again in %.0f s", restart_delay
            )
        else:
            log.warning("The tickets consumer stopped; starting it again in %.0f s", restart_delay)
        await asyncio.sleep(restart_delay)


def start() -> list[asyncio.Task[None]]:
    """Start the consumer as a task of the running event loop, unless consuming is switched off
    or BROKER_URL is unset (WP3's consumer logs why)."""
    if not (settings.consumer_enabled and settings.broker_url):
        return []
    return [asyncio.create_task(run_forever(settings.broker_url), name="tickets-consumer")]
