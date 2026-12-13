"""The circuit breaker in front of Tickets and Notifications (clients/breaker.py). No network: the
"service" is a coroutine, and the breaker reads a clock the tests move by hand."""

import asyncio

import pytest

from review_service.clients.breaker import CircuitBreaker, CircuitOpen, State

THRESHOLD, RESET = 3, 30.0


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Down(Exception):
    """What the service raises while it's down."""


class Service:
    """Counts its calls; fails while `up` is False. `gate`, if set, holds each call until set."""

    def __init__(self) -> None:
        self.calls = 0
        self.up = True
        self.gate: asyncio.Event | None = None

    async def __call__(self) -> str:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if not self.up:
            raise Down
        return "ok"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def breaker(clock: Clock) -> CircuitBreaker:
    return CircuitBreaker("Test", failure_threshold=THRESHOLD, reset_timeout=RESET, clock=clock)


@pytest.fixture
def service() -> Service:
    return Service()


async def fail(breaker: CircuitBreaker, service: Service, times: int) -> None:
    service.up = False
    for _ in range(times):
        with pytest.raises(Down):
            await breaker.call(service)


async def half_open(breaker: CircuitBreaker, service: Service, clock: Clock) -> None:
    await fail(breaker, service, THRESHOLD)
    clock.now += RESET
    assert breaker.state is State.HALF_OPEN


async def test_while_closed_calls_go_through(breaker: CircuitBreaker, service: Service) -> None:
    assert await breaker.call(service) == "ok"
    assert breaker.state is State.CLOSED


async def test_it_opens_after_threshold_failures_in_a_row_and_then_fails_fast(
    breaker: CircuitBreaker, service: Service
) -> None:
    await fail(breaker, service, THRESHOLD)

    assert breaker.state is State.OPEN
    with pytest.raises(CircuitOpen):
        await breaker.call(service)
    assert service.calls == THRESHOLD  # the service wasn't called again


async def test_a_success_resets_the_count(breaker: CircuitBreaker, service: Service) -> None:
    await fail(breaker, service, THRESHOLD - 1)
    service.up = True
    await breaker.call(service)
    await fail(breaker, service, THRESHOLD - 1)

    assert breaker.state is State.CLOSED  # never THRESHOLD failures *in a row*


async def test_it_is_half_open_once_the_reset_timeout_has_passed(
    breaker: CircuitBreaker, service: Service, clock: Clock
) -> None:
    await fail(breaker, service, THRESHOLD)
    clock.now += RESET - 0.1
    assert breaker.state is State.OPEN
    clock.now += 0.1
    assert breaker.state is State.HALF_OPEN


async def test_a_trial_call_that_works_closes_it(
    breaker: CircuitBreaker, service: Service, clock: Clock
) -> None:
    await half_open(breaker, service, clock)
    service.up = True

    assert await breaker.call(service) == "ok"
    assert breaker.state is State.CLOSED
    # Back to normal: counting starts from zero, and it can open and recover again.
    await fail(breaker, service, THRESHOLD - 1)
    assert breaker.state is State.CLOSED
    await fail(breaker, service, 1)
    assert breaker.state is State.OPEN
    clock.now += RESET
    service.up = True
    assert await breaker.call(service) == "ok"


async def test_a_trial_call_that_fails_opens_it_for_another_reset_timeout(
    breaker: CircuitBreaker, service: Service, clock: Clock
) -> None:
    await half_open(breaker, service, clock)

    await fail(breaker, service, 1)  # one failed trial is enough
    assert breaker.state is State.OPEN
    clock.now += RESET
    service.up = True
    assert await breaker.call(service) == "ok"  # the next trial goes through


async def test_only_one_trial_call_at_a_time(
    breaker: CircuitBreaker, service: Service, clock: Clock
) -> None:
    await half_open(breaker, service, clock)
    service.up, service.gate = True, asyncio.Event()

    trial = asyncio.create_task(breaker.call(service))
    await asyncio.sleep(0)  # the trial is now waiting on the service
    with pytest.raises(CircuitOpen):
        # If a second call got through it would wait on the gate: the deadline makes that a
        # failure instead of a hang.
        await asyncio.wait_for(breaker.call(service), timeout=1)

    service.gate.set()
    assert await trial == "ok"


async def test_a_cancelled_trial_lets_the_next_call_try(
    breaker: CircuitBreaker, service: Service, clock: Clock
) -> None:
    await half_open(breaker, service, clock)
    service.up, service.gate = True, asyncio.Event()

    trial = asyncio.create_task(breaker.call(service))
    await asyncio.sleep(0)
    trial.cancel()
    with pytest.raises(asyncio.CancelledError):
        await trial

    service.gate.set()
    assert await breaker.call(service) == "ok"  # not stuck waiting for a trial that's gone


async def test_calls_let_through_before_it_opened_dont_change_it(
    breaker: CircuitBreaker, service: Service, clock: Clock
) -> None:
    """They succeed, fail or are cancelled after it opened: only the trial decides, and the wait
    still counts from when it opened."""
    gate = asyncio.Event()
    works, fails, cancelled = Service(), Service(), Service()
    fails.up = False
    for slow in (works, fails, cancelled):
        slow.gate = gate
    calls = [asyncio.create_task(breaker.call(slow)) for slow in (works, fails, cancelled)]
    await asyncio.sleep(0)

    await fail(breaker, service, THRESHOLD)
    clock.now += RESET - 1
    calls[2].cancel()
    gate.set()
    results = await asyncio.gather(*calls, return_exceptions=True)

    assert [type(result) for result in results] == [str, Down, asyncio.CancelledError]
    assert breaker.state is State.OPEN
    clock.now += 1
    assert breaker.state is State.HALF_OPEN


def test_the_threshold_must_be_at_least_one() -> None:
    with pytest.raises(ValueError):
        CircuitBreaker("Test", failure_threshold=0)
