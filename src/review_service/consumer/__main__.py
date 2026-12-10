"""Entry point of the consumer worker: `python -m review_service.consumer` (`make consume`)."""

import asyncio
import logging
import signal
import sys
from functools import partial
from urllib.parse import urlsplit

from review_service.config import settings

log = logging.getLogger("review_service.consumer")


async def consume(broker_url: str) -> None:
    from review_service.consumer import handler, rabbitmq
    from review_service.db import SessionLocal, engine

    # Stop cleanly on SIGTERM (Docker/Kubernetes), as asyncio.run already does on Ctrl-C. A
    # message being handled at that moment isn't acked, so the broker delivers it again.
    main = asyncio.current_task()
    assert main is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main.cancel)

    url = urlsplit(broker_url)
    log.info("Connecting to RabbitMQ at %s:%s", url.hostname, url.port)  # no credentials in logs
    try:
        await rabbitmq.run(
            broker_url,
            settings.broker_exchange,
            settings.broker_queue,
            partial(handler.handle, sessionmaker=SessionLocal),
        )
    finally:
        await engine.dispose()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
    )
    if not settings.broker_url:
        log.error(
            "BROKER_URL is not set, so the broker consumer is disabled: EventCompleted and "
            "EventCancelled are not being consumed, and RabbitMQ drops them if our queue was "
            "never bound. Set BROKER_URL to G4's RabbitMQ."
        )
        return 0
    try:
        asyncio.run(consume(settings.broker_url))
    except KeyboardInterrupt, asyncio.CancelledError:
        log.info("Consumer stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
