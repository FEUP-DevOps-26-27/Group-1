"""The consumer on its own: `python -m review_service.consumer` (`make consume`).

The API already runs a consumer (CONSUMER_ENABLED, see service.py). Running this as well adds a
second one, which shares the queue's messages with the first.
"""

import asyncio
import logging
import signal
import sys

from review_service.config import settings
from review_service.consumer import service

log = logging.getLogger("review_service.consumer")


async def consume(broker_url: str) -> None:
    from review_service.db import engine

    # Stop cleanly on SIGTERM (Docker/Kubernetes), as asyncio.run already does on Ctrl-C. A
    # message being handled at that moment isn't acked, so the broker delivers it again.
    main = asyncio.current_task()
    assert main is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main.cancel)
    try:
        await service.run(broker_url)
    finally:
        await engine.dispose()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
    )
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
