"""Deadlines and circuit breakers on the G4 Users and Mailtrap calls (#28): the clients with an
httpx mock transport, and each breaker's clock moved by hand. No network."""

import asyncio
import contextlib
import time
from uuid import UUID

import httpx
import pytest

from review_service.clients.breaker import CircuitBreaker, State
from review_service.clients.email import Email, EmailRefused, EmailUnavailable, MailtrapSender
from review_service.clients.notifications import (
    Notifications,
    NotificationsUnavailable,
    close_notifications,
    get_notifications,
)
from review_service.clients.users import UsersClient, UsersUnavailable
from review_service.config import settings

USER = UUID("550e8400-e29b-41d4-a716-446655440000")
EVENT = UUID("8b2e4f10-1c3d-4e5f-a6b7-c8d9e0f1a2b3")
SENDER = "DCN Reviews <reviews@dcn.test>"
EMAIL = Email(to_name="Ana", to_email="ana@example.org", subject="Hi", text="Body")
THRESHOLD, OPEN_FOR = 3, 60.0
CONTACT = httpx.Response(200, json={"user_id": str(USER), "name": "Ana", "email": "a@b.org"})
SENT = httpx.Response(200, json={"success": True, "message_ids": ["m-1"]})


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Service:
    """A mock transport's handler: counts the requests, and answers `answer` after `delay`
    seconds, or raises `error`."""

    def __init__(self, answer: httpx.Response) -> None:
        self.answer = answer
        self.error: Exception | None = None
        self.delay = 0.0
        self.requests = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.answer


def breaker(name: str, clock: Clock) -> CircuitBreaker:
    return CircuitBreaker(name, failure_threshold=THRESHOLD, open_for=OPEN_FOR, clock=clock)


def users(service: Service, clock: Clock, timeout: float = 5.0) -> UsersClient:
    return UsersClient(
        "https://users.test",
        "key",
        timeout,
        breaker=breaker("G4 Users", clock),
        transport=httpx.MockTransport(service),
    )


def mailtrap(service: Service, clock: Clock, timeout: float = 10.0) -> MailtrapSender:
    return MailtrapSender(
        "token",
        SENDER,
        timeout=timeout,
        breaker=breaker("Mailtrap", clock),
        transport=httpx.MockTransport(service),
    )


def problem(status: int, detail: str = "x") -> httpx.Response:
    return httpx.Response(status, json={"status": status, "detail": detail, "errors": [detail]})


FAILURES = [
    pytest.param(problem(503), None, id="5xx"),
    pytest.param(problem(429), None, id="429"),
    pytest.param(problem(401), None, id="key-refused"),
    pytest.param(problem(403), None, id="forbidden"),
    pytest.param(None, httpx.ConnectError("refused"), id="connection-error"),
    pytest.param(None, httpx.ReadTimeout("slow"), id="read-timeout"),
]


@pytest.fixture
def clock() -> Clock:
    return Clock()


# ---------------------------------------------------------------- G4 Users


async def test_a_slow_users_service_fails_at_the_deadline(clock: Clock) -> None:
    service = Service(CONTACT)
    service.delay = 5
    started = time.monotonic()

    with pytest.raises(UsersUnavailable, match=r"didn't answer within 0\.05 s") as raised:
        await users(service, clock, timeout=0.05).get_contact(USER)

    assert time.monotonic() - started < 1
    assert raised.value.attempted


@pytest.mark.parametrize(("answer", "error"), FAILURES)
async def test_users_failures_open_the_circuit(
    clock: Clock, answer: httpx.Response | None, error: Exception | None
) -> None:
    service = Service(answer or CONTACT)
    service.error = error
    client = users(service, clock)
    for _ in range(THRESHOLD):
        with pytest.raises(UsersUnavailable) as raised:
            await client.get_contact(USER)
        assert raised.value.attempted

    with pytest.raises(UsersUnavailable, match="G4 Users circuit is open") as raised:
        await client.get_contact(USER)

    assert not raised.value.attempted
    assert service.requests == THRESHOLD  # G4 wasn't called while open
    assert client.breaker.state is State.OPEN


async def test_a_user_g4_doesnt_have_isnt_a_failure(clock: Clock) -> None:
    service = Service(problem(503))
    client = users(service, clock)
    for answer in (problem(503), problem(503), problem(404, "user not found")) * 2:
        service.answer = answer
        with contextlib.suppress(UsersUnavailable):
            await client.get_contact(USER)

    assert client.breaker.state is State.CLOSED  # never 3 failures in a row
    assert service.requests == 6


async def test_after_open_for_one_trial_call_closes_the_circuit(clock: Clock) -> None:
    service = Service(problem(503))
    client = users(service, clock)
    for _ in range(THRESHOLD):
        with pytest.raises(UsersUnavailable):
            await client.get_contact(USER)
    service.answer = CONTACT
    clock.now += OPEN_FOR

    contact = await client.get_contact(USER)

    assert contact is not None and contact.name == "Ana"
    assert client.breaker.state is State.CLOSED


async def test_users_without_settings_is_not_attempted() -> None:
    with pytest.raises(UsersUnavailable, match="USERS_URL") as raised:
        await UsersClient(None, None).get_contact(USER)
    assert not raised.value.attempted


# ---------------------------------------------------------------- Mailtrap


async def test_a_slow_mailtrap_fails_at_the_deadline(clock: Clock) -> None:
    service = Service(SENT)
    service.delay = 5

    with pytest.raises(EmailUnavailable, match=r"didn't answer within 0\.05 s") as raised:
        await mailtrap(service, clock, timeout=0.05).send(EMAIL)

    assert raised.value.attempted


@pytest.mark.parametrize(("answer", "error"), FAILURES)
async def test_mailtrap_failures_open_the_circuit(
    clock: Clock, answer: httpx.Response | None, error: Exception | None
) -> None:
    service = Service(answer or SENT)
    service.error = error
    sender = mailtrap(service, clock)
    for _ in range(THRESHOLD):
        with pytest.raises(EmailUnavailable):
            await sender.send(EMAIL)

    with pytest.raises(EmailUnavailable, match="Mailtrap circuit is open") as raised:
        await sender.send(EMAIL)

    assert not raised.value.attempted
    assert service.requests == THRESHOLD


@pytest.mark.parametrize("status", [400, 422])
async def test_mailtrap_refusing_one_email_isnt_a_failure(clock: Clock, status: int) -> None:
    service = Service(problem(status, "invalid address"))
    sender = mailtrap(service, clock)
    for _ in range(THRESHOLD + 2):
        with pytest.raises(EmailRefused) as raised:
            await sender.send(EMAIL)
        assert raised.value.attempted

    assert sender.breaker.state is State.CLOSED
    assert service.requests == THRESHOLD + 2


async def test_mailtrap_without_settings_is_not_attempted() -> None:
    with pytest.raises(EmailUnavailable, match="MAILTRAP_API_TOKEN") as raised:
        await MailtrapSender(None, SENDER).send(EMAIL)
    assert not raised.value.attempted


# ---------------------------------------------------------------- Users + Mailtrap


async def test_while_mailtrap_is_open_g4_is_not_asked(clock: Clock) -> None:
    g4, mail = Service(CONTACT), Service(problem(503))
    notifications = Notifications(users(g4, clock), mailtrap(mail, clock))
    for _ in range(THRESHOLD):
        with pytest.raises(NotificationsUnavailable) as raised:
            await notifications.send_review_invitation(USER, EVENT)
        assert raised.value.attempted

    with pytest.raises(NotificationsUnavailable, match="Mailtrap circuit is open") as raised:
        await notifications.send_review_invitation(USER, EVENT)

    assert not raised.value.attempted
    assert (g4.requests, mail.requests) == (THRESHOLD, THRESHOLD)


async def test_while_users_is_open_nothing_is_sent(clock: Clock) -> None:
    g4, mail = Service(problem(503)), Service(SENT)
    notifications = Notifications(users(g4, clock), mailtrap(mail, clock))
    for _ in range(THRESHOLD):
        with pytest.raises(NotificationsUnavailable):
            await notifications.send_review_invitation(USER, EVENT)

    with pytest.raises(NotificationsUnavailable, match="G4 Users circuit is open") as raised:
        await notifications.send_review_invitation(USER, EVENT)

    assert not raised.value.attempted
    assert (g4.requests, mail.requests) == (THRESHOLD, 0)


async def test_the_breakers_come_from_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "circuit_failure_threshold", 5)
    monkeypatch.setattr(settings, "circuit_open_s", 30.0)
    monkeypatch.setattr(settings, "users_timeout_s", 2.0)
    monkeypatch.setattr(settings, "mail_timeout_s", 4.0)
    get_notifications.cache_clear()

    built = get_notifications()

    for client, name, timeout in ((built.users, "G4 Users", 2.0), (built.email, "Mailtrap", 4.0)):
        assert (client.breaker.name, client.breaker.failure_threshold) == (name, 5)
        assert (client.breaker.open_for, client.timeout) == (30.0, timeout)
    await close_notifications()
