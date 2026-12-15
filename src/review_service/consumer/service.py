"""Running the broker consumer, inside the API (main.py) or on its own (`make consume`).

Render's free tier has no background workers, so in production the consumer is a task of the API
process. If it stops, because the broker is unreachable or refuses our declarations, it starts
again after a delay, and the API keeps serving requests meanwhile.

Next to it runs WP4's retry loop (dlq.py): a message that fails is stored and acked, retried with
backoff, and after RETRY_MAX_ATTEMPTS attempts (default 5) it ends in the dead-letter queue. It
serves G2's messages and G3's tickets (ticket_holders/service.py): one loop, one pair of tables.
The loop has its own task, so it keeps retrying while the broker is unreachable.
"""

import asyncio
import logging
from functools import partial
from urllib.parse import urlsplit

from review_service import dlq, routing
from review_service.config import settings
from review_service.consumer import handler, rabbitmq
from review_service.db import SessionLocal
from review_service.observability.metrics import BROKER_MESSAGES, track_broker

log = logging.getLogger("review_service.consumer")

handle = partial(handler.handle, sessionmaker=SessionLocal)  # G2's messages
# What the retry loop runs: each stored message goes to the handler of its type, G2's or G3's.
retry_handle = partial(routing.handle, sessionmaker=SessionLocal)


async def consume(body: bytes) -> None:
    """`handle`, for a message from the broker: an invalid one goes to our dead-letter queue."""
    try:
        outcome = await handle(body)
    except Exception:
        BROKER_MESSAGES.labels("FAILED").inc()
        raise
    BROKER_MESSAGES.labels(outcome.value).inc()
    if outcome is handler.Outcome.IGNORED:
        raise rabbitmq.Unprocessable("invalid message")


def broker_status() -> str | None:
    """For /health: UP or DOWN while this process runs a consumer, None if it runs none."""
    if not (settings.consumer_enabled and settings.broker_url):
        return None
    return "UP" if rabbitmq.is_connected() else "DOWN"


track_broker(rabbitmq.is_connected)


RESTART_DELAY = 10.0  # seconds to wait before starting a consumer that stopped

BROKER_URL_MISSING = (
    "BROKER_URL is not set, so the broker consumer is disabled: EventCompleted and EventCancelled "
    "are not being consumed, and RabbitMQ drops them if our queue was never bound. Set BROKER_URL "
    "to G4's RabbitMQ."
)


async def run(broker_url: str) -> None:
    """Consume until cancelled, or until the broker connection fails."""
    url = urlsplit(broker_url)
    log.info("Connecting to RabbitMQ at %s:%s", url.hostname, url.port)  # no credentials in logs
    await rabbitmq.run(
        broker_url,
        settings.broker_exchange,
        settings.broker_queue,
        consume,
        on_failure=partial(dlq.capture_failure, sessions=SessionLocal),
    )


async def run_forever(broker_url: str, restart_delay: float = RESTART_DELAY) -> None:
    """`run`, started again `restart_delay` seconds after each stop, until cancelled."""
    while True:
        try:
            await run(broker_url)
        except Exception:
            log.exception("The broker consumer stopped; starting it again in %.0f s", restart_delay)
        else:
            log.warning("The broker consumer stopped; starting it again in %.0f s", restart_delay)
        await asyncio.sleep(restart_delay)


def start() -> list[asyncio.Task[None]]:
    """Start the consumer and the retry loop as tasks of the running event loop, unless the
    consumer is switched off."""
    if not settings.consumer_enabled:
        log.info("The broker consumer is switched off (CONSUMER_ENABLED=false)")
        return []
    if not settings.broker_url:
        log.error(BROKER_URL_MISSING)
        return []
    return [
        asyncio.create_task(run_forever(settings.broker_url), name="broker-consumer"),
        asyncio.create_task(dlq.run_retry_loop(SessionLocal, retry_handle), name="message-retries"),
    ]
