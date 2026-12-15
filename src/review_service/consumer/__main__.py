"""The consumer on its own: `python -m review_service.consumer` (`make consume`).

The API already runs a consumer (CONSUMER_ENABLED, see service.py). Running this as well adds a
second one, which shares the queue's messages with the first.
"""

import asyncio
import logging
import signal
import sys
from contextlib import suppress

from review_service import dlq
from review_service.config import settings
from review_service.consumer import service
from review_service.observability import configure_logging

log = logging.getLogger("review_service.consumer")


async def consume(broker_url: str) -> None:
    from review_service.db import SessionLocal, engine

    # Stop cleanly on SIGTERM (Docker/Kubernetes), as asyncio.run already does on Ctrl-C. A
    # message being handled at that moment isn't acked, so the broker delivers it again.
    main = asyncio.current_task()
    assert main is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main.cancel)
    retries = asyncio.create_task(dlq.run_retry_loop(SessionLocal, service.retry_handle))  # WP4
    try:
        await service.run(broker_url)
    finally:
        retries.cancel()
        with suppress(asyncio.CancelledError):
            await retries
        await engine.dispose()


def main() -> int:
    configure_logging(settings.log_format, settings.log_level)
    if not settings.broker_url:
        log.error(service.BROKER_URL_MISSING)
        return 0
    try:
        asyncio.run(consume(settings.broker_url))
    except KeyboardInterrupt, asyncio.CancelledError:
        log.info("Consumer stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
