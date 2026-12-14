"""Unit tests of the G4 Users client (an httpx mock transport, no network)."""

import logging
from uuid import UUID

import httpx
import pytest

from review_service.clients.users import Contact, UsersClient, UsersUnavailable

USER = UUID("550e8400-e29b-41d4-a716-446655440000")
KEY = "test-service-key"


def users(handler) -> UsersClient:
    return UsersClient("https://users.test", KEY, transport=httpx.MockTransport(handler))


def problem(status: int, detail: str) -> httpx.Response:
    body = {"type": "about:blank", "title": "x", "status": status, "detail": detail}
    return httpx.Response(status, json=body)


async def test_returns_the_users_name_and_email() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        user = {"user_id": str(USER), "name": "Ana", "email": "ana@example.org", "roles": []}
        return httpx.Response(200, json=user)

    contact = await users(handler).get_contact(USER)

    assert contact == Contact(name="Ana", email="ana@example.org")
    assert "ana@example.org" not in repr(contact)  # kept out of logs
    [request] = seen
    assert request.method == "GET"
    assert request.url == f"https://users.test/users/{USER}"
    assert request.headers["X-Service-Key"] == KEY


async def test_a_user_g4_does_not_have_is_none() -> None:
    contact = await users(lambda _: problem(404, "user not found")).get_contact(USER)

    assert contact is None


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(problem(401, "authentication required"), id="no-key"),
        pytest.param(problem(403, "not the account owner"), id="wrong-key"),
        pytest.param(problem(404, "no such route"), id="wrong-url"),
        pytest.param(httpx.Response(404, text="Not Found"), id="not-g4"),
        pytest.param(problem(503, "Service Unavailable"), id="down"),
        pytest.param(httpx.Response(200, json={"user_id": str(USER)}), id="no-email"),
        pytest.param(httpx.Response(200, text="<html>"), id="not-json"),
        pytest.param(httpx.Response(200, json=["a list"]), id="not-an-object"),
    ],
)
async def test_other_answers_are_unavailable(response: httpx.Response) -> None:
    with pytest.raises(UsersUnavailable):
        await users(lambda _: response).get_contact(USER)


async def test_refused_key_is_logged_as_an_error(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR), pytest.raises(UsersUnavailable):
        await users(lambda _: problem(401, "authentication required")).get_contact(USER)

    assert "Users answered 401: authentication required" in caplog.text


async def test_connection_error_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(UsersUnavailable, match="ConnectError"):
        await users(handler).get_contact(USER)


@pytest.mark.parametrize(
    ("url", "key", "missing"),
    [
        (None, KEY, "USERS_URL not set"),
        ("https://users.test", None, "USERS_SERVICE_KEY not set"),
        ("", "", "USERS_URL and USERS_SERVICE_KEY not set"),
    ],
)
async def test_without_settings_nothing_is_sent(url: str | None, key: str | None, missing: str):
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request without the settings")

    client = UsersClient(url, key, transport=httpx.MockTransport(handler))

    with pytest.raises(UsersUnavailable, match=missing):
        await client.get_contact(USER)
    await client.aclose()
