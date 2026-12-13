"""Unit tests for `clients/notifications.py` (report §5.3.2). No DB; G4 is a mock transport."""

import json
from uuid import uuid4

import httpx
import pytest

from review_service.clients.notifications import NotificationsClient, NotificationsUnavailable


def client_for(handler) -> NotificationsClient:
    return NotificationsClient("http://notifications", transport=httpx.MockTransport(handler))


async def test_request_follows_the_contract() -> None:
    seen: list[httpx.Request] = []

    def accept(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(202)

    client = client_for(accept)
    user_id, event_id = uuid4(), uuid4()
    await client.send_review_invitation(user_id, event_id, "https://front.test/review")
    await client.send_review_invitation(user_id, event_id)  # the same invitation, no link
    await client.send_review_invitation(uuid4(), event_id)  # another attendee

    first, again, other = seen
    assert (first.method, first.url.path) == ("POST", "/api/v1/notifications")
    assert first.headers["X-Service-Name"] == "reviews"
    assert json.loads(first.content) == {
        "userId": str(user_id),
        "channel": "EMAIL",
        "template": "REVIEW_INVITATION",
        "data": {"eventId": str(event_id), "reviewUrl": "https://front.test/review"},
    }
    assert json.loads(again.content)["data"] == {"eventId": str(event_id)}
    # The same key on every attempt of one invitation, so G4 can drop a repeat.
    assert first.headers["Idempotency-Key"] == again.headers["Idempotency-Key"]
    assert other.headers["Idempotency-Key"] != first.headers["Idempotency-Key"]


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize(
    "handler",
    [_timeout, lambda _: httpx.Response(503), lambda _: httpx.Response(404)],
    ids=["timeout", "503", "404"],
)
async def test_anything_but_2xx_raises_notifications_unavailable(handler) -> None:
    with pytest.raises(NotificationsUnavailable):
        await client_for(handler).send_review_invitation(uuid4(), uuid4())
