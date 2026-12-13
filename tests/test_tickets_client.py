"""Unit tests for `clients/tickets.py` (report §5.3.1). No DB; Tickets is a mock transport."""

import asyncio
import time
from uuid import UUID, uuid4

import httpx
import pytest

from review_service.clients import notifications as notifications_module
from review_service.clients import tickets as tickets_module
from review_service.clients.breaker import CircuitBreaker, State
from review_service.clients.tickets import TicketsClient, TicketsUnavailable
from review_service.config import settings

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def client_for(
    handler, *, breaker: CircuitBreaker | None = None, timeout: float = 2.0
) -> TicketsClient:
    return TicketsClient(
        "http://tickets", timeout, breaker=breaker, transport=httpx.MockTransport(handler)
    )


def ticket(event_id: UUID, user_id: UUID) -> dict[str, str]:
    """A ticket as G3 sends it (§5.3.1)."""
    return {
        "ticketId": str(uuid4()),
        "eventId": str(event_id),
        "userId": str(user_id),
        "status": "VALIDATED",
        "validatedAt": "2026-11-02T19:42:00Z",
    }


async def test_non_empty_list_means_attended():
    event_id, user_id = uuid4(), uuid4()
    ticket = {"userId": str(user_id), "eventId": str(event_id), "status": "VALIDATED"}
    tickets = client_for(lambda _: httpx.Response(200, json=[ticket]))

    assert await tickets.has_attended(event_id, user_id) is True


async def test_empty_list_means_not_attended():
    tickets = client_for(lambda _: httpx.Response(200, json=[]))

    assert await tickets.has_attended(uuid4(), uuid4()) is False


async def test_request_follows_the_contract():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    event_id, user_id = uuid4(), uuid4()
    await client_for(handler).has_attended(event_id, user_id)

    [request] = seen
    assert request.method == "GET"
    assert request.url.path == "/api/v1/tickets"
    assert dict(request.url.params) == {
        "eventId": str(event_id),
        "userId": str(user_id),
        "status": "VALIDATED",
    }
    assert request.headers["X-Service-Name"] == "reviews"


async def test_extra_response_fields_are_ignored():
    """§5.3.1: other fields may be added freely."""
    ticket = {"userId": str(uuid4()), "eventId": str(uuid4()), "seat": "A1", "price": {"eur": 5}}
    tickets = client_for(lambda _: httpx.Response(200, json=[ticket, {"unexpected": True}]))

    assert await tickets.has_attended(uuid4(), uuid4()) is True


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def _refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        _timeout,
        _refused,
        lambda _: httpx.Response(500),
        lambda _: httpx.Response(503),
    ],
    ids=["timeout", "connect-error", "500", "503"],
)
async def test_failures_raise_tickets_unavailable(handler):
    with pytest.raises(TicketsUnavailable):
        await client_for(handler).has_attended(uuid4(), uuid4())


@pytest.mark.parametrize("status_code", [400, 404])
async def test_unexpected_4xx_raises_tickets_unavailable(status_code: int):
    """Open question in the plan: we can't verify attendance, so treat a 4xx as unavailable."""
    tickets = client_for(lambda _: httpx.Response(status_code))

    with pytest.raises(TicketsUnavailable):
        await tickets.has_attended(uuid4(), uuid4())


# ---- Who attended: the list for the review invitations (WP5) ----------------------------------


async def test_list_attendees_follows_the_contract():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    event_id = uuid4()
    await client_for(handler).list_attendees(event_id)

    [request] = seen
    assert request.url.path == "/api/v1/tickets"
    assert dict(request.url.params) == {"eventId": str(event_id), "status": "VALIDATED"}
    assert request.headers["X-Service-Name"] == "reviews"


async def test_list_attendees_returns_each_attendee_once():
    event_id, ana, rui = uuid4(), uuid4(), uuid4()
    tickets = [ticket(event_id, ana), ticket(event_id, rui), ticket(event_id, ana)]  # Ana: 2
    client = client_for(lambda _: httpx.Response(200, json=tickets))

    assert await client.list_attendees(event_id) == {ana, rui}


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=[{"ticketId": "f1e2d3c4"}]),
        httpx.Response(200, json=[{"userId": "not-a-uuid"}]),
        httpx.Response(200, json={"tickets": []}),
        httpx.Response(200, content=b"<html>oops</html>"),
    ],
    ids=["no-userId", "bad-userId", "not-a-list", "invalid-json"],
)
async def test_list_attendees_doesnt_guess_from_a_body_it_doesnt_understand(response):
    """One bad ticket fails the whole list: inviting only some attendees would be wrong."""
    with pytest.raises(TicketsUnavailable):
        await client_for(lambda _: response).list_attendees(uuid4())


# ---- Resilience: timeout and circuit breaker (WP5), shared with the Notifications client ------


async def test_without_tickets_url_nothing_is_sent():
    def must_not_be_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request to {request.url}")

    client = TicketsClient(None, transport=httpx.MockTransport(must_not_be_called))
    with pytest.raises(TicketsUnavailable) as raised:
        await client.has_attended(uuid4(), uuid4())
    assert raised.value.attempted is False


def answering_after(seconds: float):
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(seconds)
        return httpx.Response(200, json=[])

    return slow


async def test_a_slow_answer_times_out_and_counts_as_a_failure():
    """The deadline is for the whole request, whatever httpx's per-step timeouts do."""
    breaker = CircuitBreaker("Tickets", failure_threshold=1)
    client = client_for(answering_after(5), timeout=0.05, breaker=breaker)
    started = time.monotonic()
    with pytest.raises(TicketsUnavailable):
        await client.has_attended(uuid4(), uuid4())

    assert time.monotonic() - started < 1
    assert breaker.state is State.OPEN


async def test_the_attendee_list_may_take_longer_than_one_users_check():
    timeouts: list[dict] = []  # what httpx itself was told, for each request

    async def slow(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        return await answering_after(0.2)(request)

    client = client_for(slow, timeout=0.05)
    assert await client.list_attendees(uuid4()) == set()  # within LIST_TIMEOUT_S
    with pytest.raises(TicketsUnavailable):
        await client.has_attended(uuid4(), uuid4())  # past the client's own 0.05 s

    assert [t["read"] for t in timeouts] == [tickets_module.LIST_TIMEOUT_S, 0.05]


@pytest.mark.parametrize(
    ("module", "url"),
    [
        (tickets_module, None),
        (tickets_module, "http://tickets"),
        (notifications_module, "http://notifications"),
    ],
    ids=["tickets-unset", "tickets", "notifications"],
)
async def test_each_client_is_built_once_and_closed_with_the_app(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, module, url
):
    """One client, and so one breaker, for the API and the invitation job."""
    name = module.__name__.rsplit(".", 1)[1]  # tickets | notifications
    get, close = getattr(module, f"get_{name}_client"), getattr(module, f"close_{name}_client")
    monkeypatch.setattr(settings, f"{name}_url", url)
    monkeypatch.setattr(settings, "circuit_failure_threshold", 7)
    monkeypatch.setattr(settings, "circuit_reset_s", 12.0)
    get.cache_clear()

    shared = get()
    assert get() is shared
    assert (shared.breaker.failure_threshold, shared.breaker.reset_timeout) == (7, 12.0)
    assert ("TICKETS_URL is not set" in caplog.text) == (url is None)

    await close()
    await close()  # nothing left to close: no error
    assert shared._http.is_closed and get.cache_info().currsize == 0


@pytest.mark.parametrize(
    "handler",
    [_timeout, _refused, lambda _: httpx.Response(500), lambda _: httpx.Response(503)],
    ids=["timeout", "connect-error", "500", "503"],
)
async def test_failures_in_a_row_open_the_circuit(handler):
    calls = 0

    def counted(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return handler(request)

    client = client_for(counted, breaker=CircuitBreaker("Tickets", failure_threshold=2))
    for _ in range(2):
        with pytest.raises(TicketsUnavailable):
            await client.has_attended(uuid4(), uuid4())

    with pytest.raises(TicketsUnavailable) as raised:
        await client.list_attendees(uuid4())  # one breaker for both questions
    assert raised.value.attempted is False
    assert calls == 2  # the third call never reached Tickets


@pytest.mark.parametrize(
    "response",
    [httpx.Response(404), httpx.Response(200, content=b"<html>oops</html>")],
    ids=["404", "invalid-json"],
)
async def test_an_answer_we_dont_like_doesnt_open_the_circuit(response: httpx.Response):
    """Tickets answered, so it is up: our contract is what's wrong, and failing fast won't help."""
    client = client_for(lambda _: response, breaker=CircuitBreaker("Tickets", failure_threshold=1))
    for _ in range(2):
        with pytest.raises(TicketsUnavailable):
            await client.has_attended(uuid4(), uuid4())

    assert client.breaker.state is State.CLOSED


async def test_the_circuit_closes_once_tickets_answers_again():
    now = [0.0]
    up = False

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[]) if up else httpx.Response(503)

    breaker = CircuitBreaker("Tickets", failure_threshold=1, reset_timeout=30, clock=lambda: now[0])
    client = client_for(handler, breaker=breaker)
    with pytest.raises(TicketsUnavailable):
        await client.has_attended(uuid4(), uuid4())

    now[0] += 30
    up = True
    assert await client.has_attended(uuid4(), uuid4()) is False  # the trial call
    assert breaker.state is State.CLOSED
