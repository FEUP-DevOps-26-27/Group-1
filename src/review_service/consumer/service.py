"""Running the broker consumer, inside the API (main.py) or on its own (`make consume`).

Render's free tier has no background workers, so in production the consumer is a task of the API
process. If it stops, because the broker is unreachable or refuses our declarations, it starts
again after a delay, and the API keeps serving requests meanwhile.
"""

import asyncio
import logging
from functools import partial
from urllib.parse import urlsplit

from review_service.config import settings
from review_service.consumer import handler, rabbitmq
from review_service.db import SessionLocal

log = logging.getLogger("review_service.consumer")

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
        partial(handler.handle, sessionmaker=SessionLocal),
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


def start() -> asyncio.Task[None] | None:
    """Start the consumer as a task of the running event loop, unless it's switched off."""
    if not settings.consumer_enabled:
        log.info("The broker consumer is switched off (CONSUMER_ENABLED=false)")
        return None
    if not settings.broker_url:
        log.error(BROKER_URL_MISSING)
        return None
    return asyncio.create_task(run_forever(settings.broker_url), name="broker-consumer")
