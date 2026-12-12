"""Keeps the free Render instance awake.

Render spins a free web service down after 15 minutes without incoming requests, and waking it
takes about a minute, longer than G4's Gateway waits. Render sets RENDER_EXTERNAL_URL to the
service's public URL; a request to it goes through Render's proxy, so it counts as incoming
traffic (one to localhost wouldn't). Anywhere else the variable is unset and nothing runs.

A hosted uptime monitor, or a hosted Prometheus scraping /metrics (WP6), could replace this.
"""

import asyncio
import logging

import httpx

from review_service.config import settings

log = logging.getLogger(__name__)

INTERVAL = 10 * 60.0  # seconds between two requests: under Render's 15 minutes


async def ping_forever(url: str, client: httpx.AsyncClient, interval: float = INTERVAL) -> None:
    """Request `url`/health every `interval` seconds, until cancelled."""
    target = f"{url.rstrip('/')}/health"
    while True:
        await asyncio.sleep(interval)
        try:
            response = await client.get(target)
        except httpx.HTTPError as exc:
            log.warning("Keep-alive request to %s failed: %s", target, exc)
        else:
            log.debug("Keep-alive request to %s: %d", target, response.status_code)


async def _run(url: str) -> None:
    async with httpx.AsyncClient(timeout=30.0) as client:
        await ping_forever(url, client)


def start() -> asyncio.Task[None] | None:
    """Start the keep-alive requests as a task of the running event loop, on Render only."""
    if not settings.render_external_url:
        return None
    log.info(
        "Keep-alive: requesting %s/health every %.0f min",
        settings.render_external_url,
        INTERVAL / 60,
    )
    return asyncio.create_task(_run(settings.render_external_url), name="keep-alive")
