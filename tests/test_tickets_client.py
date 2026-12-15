"""Unit tests for `clients/tickets.py` (report §5.3.1). No DB; G3 is a mock transport."""

from typing import Any
from uuid import uuid4

import httpx
import pytest

from review_service.auth import Identity
from review_service.clients.tickets import TicketsClient, TicketsUnavailable
from review_service.schemas import Role

pytestmark = pytest.mark.anyio

USER = Identity(user_id=uuid4(), role=Role.USER, token="the-users-token")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def client_for(handler) -> TicketsClient:
    return TicketsClient("http://gateway", transport=httpx.MockTransport(handler))


def page(*statuses: str) -> dict[str, Any]:
    """G3's `GET /tickets/me` body, trimmed to what we read."""
    items = [{"ticketId": str(uuid4()), "status": status} for status in statuses]
    return {"items": items, "page": 1, "pageSize": 100, "total": len(items)}


@pytest.mark.parametrize(
    ("statuses", "attended"),
    [
        (["EXPIRED"], True),  # G3 expires valid tickets when the Event completes
        (["VALID"], True),  # G3 hasn't processed EventCompleted yet
        (["RETURNED", "EXPIRED"], True),
        (["RETURNED"], False),
        (["CANCELLED"], False),
        ([], False),
    ],
)
async def test_a_ticket_held_to_the_end_means_attended(statuses: list[str], attended: bool):
    tickets = client_for(lambda _: httpx.Response(200, json=page(*statuses)))

    assert await tickets.has_attended(uuid4(), USER) is attended


async def test_asks_g3_as_the_user():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=page())

    event_id = uuid4()
    await client_for(handler).has_attended(event_id, USER)

    [request] = seen
    assert request.method == "GET"
    assert request.url.path == "/tickets/me"
    assert dict(request.url.params) == {"eventId": str(event_id), "pageSize": "100"}
    assert request.headers["Authorization"] == "Bearer the-users-token"


async def test_extra_response_fields_are_ignored():
    body = page("EXPIRED")
    body["items"][0] |= {"event": {"title": "Jazz night"}, "venue": {"name": "Coliseu"}}
    tickets = client_for(lambda _: httpx.Response(200, json=body))

    assert await tickets.has_attended(uuid4(), USER) is True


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
        lambda _: httpx.Response(200, json=[]),  # not G3's page format
        lambda _: httpx.Response(200, text="not json"),
    ],
    ids=["timeout", "connect-error", "500", "503", "unexpected-body", "not-json"],
)
async def test_failures_raise_tickets_unavailable(handler):
    with pytest.raises(TicketsUnavailable):
        await client_for(handler).has_attended(uuid4(), USER)


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
async def test_a_4xx_raises_tickets_unavailable(status_code: int):
    """We can't verify attendance, so we don't guess."""
    tickets = client_for(lambda _: httpx.Response(status_code))

    with pytest.raises(TicketsUnavailable):
        await tickets.has_attended(uuid4(), USER)


async def test_without_a_url_attendance_is_unavailable():
    with pytest.raises(TicketsUnavailable):
        await TicketsClient(None).has_attended(uuid4(), USER)
