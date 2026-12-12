"""The keep-alive requests that stop the free Render instance from spinning down."""

import asyncio

import httpx
import pytest

from review_service import keepalive
from review_service.config import settings


async def requests_made(handler, count: int) -> list[httpx.Request]:
    """Run ping_forever with no wait until `handler` has seen `count` requests."""
    seen: list[httpx.Request] = []
    done = asyncio.Event()

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == count:
            done.set()
        return handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
        task = asyncio.create_task(
            keepalive.ping_forever("https://reviews.onrender.com/", client, interval=0)
        )
        await asyncio.wait_for(done.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    return seen


async def test_it_requests_health_on_the_public_url() -> None:
    seen = await requests_made(lambda _: httpx.Response(200), count=2)
    assert [str(r.url) for r in seen] == ["https://reviews.onrender.com/health"] * 2


async def test_it_keeps_going_after_a_failed_request() -> None:
    calls = 0

    def flaky(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(200)

    assert len(await requests_made(flaky, count=3)) == 3


def test_it_only_runs_on_render(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "render_external_url", None)
    assert keepalive.start() is None
