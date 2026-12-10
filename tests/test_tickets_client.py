"""Unit tests for `clients/tickets.py` (report §5.3.1). No DB; Tickets is a mock transport."""

from uuid import uuid4

import httpx
import pytest

from review_service.clients.tickets import TicketsClient, TicketsUnavailable

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def client_for(handler) -> TicketsClient:
    return TicketsClient("http://tickets", transport=httpx.MockTransport(handler))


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
