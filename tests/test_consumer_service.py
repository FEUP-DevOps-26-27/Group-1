"""Starting the consumer inside the API, and starting it again when it stops."""

import asyncio
import logging

import pytest

from review_service import dlq
from review_service.config import settings
from review_service.consumer import service


async def test_a_stopped_consumer_starts_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    second_start = asyncio.Event()

    async def run(_: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("broker unreachable")
        second_start.set()
        await asyncio.Event().wait()  # consume until cancelled

    monkeypatch.setattr(service, "run", run)
    task = asyncio.create_task(service.run_forever("amqp://broker", restart_delay=0))
    await asyncio.wait_for(second_start.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 2


async def test_the_consumer_and_the_retry_loop_start_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []

    async def run_forever(url: str) -> None:
        assert url == "amqp://broker"
        started.append("consumer")

    async def run_retry_loop(_sessions: object, handle: object) -> None:
        assert handle is service.retry_handle  # each stored message goes to its type's handler
        started.append("retries")

    monkeypatch.setattr(settings, "consumer_enabled", True)
    monkeypatch.setattr(settings, "broker_url", "amqp://broker")
    monkeypatch.setattr(service, "run_forever", run_forever)
    monkeypatch.setattr(dlq, "run_retry_loop", run_retry_loop)
    tasks = service.start()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
    assert sorted(started) == ["consumer", "retries"]


async def test_the_consumer_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "consumer_enabled", False)
    monkeypatch.setattr(settings, "broker_url", "amqp://broker")
    assert service.start() == []


async def test_without_a_broker_url_the_consumer_logs_an_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "consumer_enabled", True)
    monkeypatch.setattr(settings, "broker_url", None)
    with caplog.at_level(logging.ERROR):
        assert service.start() == []
    assert "BROKER_URL is not set" in caplog.text
