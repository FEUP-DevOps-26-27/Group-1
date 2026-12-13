"""Unit tests for `clients/tickets.py` (report §5.3.1). No DB; Tickets is a mock transport."""

from uuid import UUID, uuid4

import httpx
import pytest

from review_service.clients import tickets as tickets_module
from review_service.clients.tickets import TicketsClient, TicketsUnavailable

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def client_for(handler, *, timeout: float = 2.0) -> TicketsClient:
    return TicketsClient("http://tickets", timeout, transport=httpx.MockTransport(handler))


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


async def test_the_attendee_list_may_take_longer_than_one_users_check():
    timeouts: list[dict] = []  # what httpx was told, for each request

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, json=[])

    client = client_for(handler, timeout=0.05)
    await client.list_attendees(uuid4())
    await client.has_attended(uuid4(), uuid4())

    assert [t["read"] for t in timeouts] == [tickets_module.LIST_TIMEOUT_S, 0.05]


@pytest.mark.parametrize("base_url", [None, ""])
async def test_without_tickets_url_every_call_is_unavailable(base_url: str | None):
    """TICKETS_URL unset: no request is sent, neither for one user nor for the attendee list."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=[])

    client = TicketsClient(base_url, transport=httpx.MockTransport(handler))

    with pytest.raises(TicketsUnavailable, match="TICKETS_URL is not set"):
        await client.has_attended(uuid4(), uuid4())
    with pytest.raises(TicketsUnavailable, match="TICKETS_URL is not set"):
        await client.list_attendees(uuid4())
    assert sent == []
