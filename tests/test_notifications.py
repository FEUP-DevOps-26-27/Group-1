"""Unit tests of the invitation email: Mailtrap's API (an httpx mock transport), and G4's Users
plus Mailtrap together (fakes of both). No network."""

import json
import logging
from uuid import UUID

import httpx
import pytest

from review_service.clients.email import (
    Email,
    EmailUnavailable,
    MailtrapSender,
    Region,
    send_url,
)
from review_service.clients.notifications import (
    CATEGORY,
    SUBJECT,
    NoSuchUser,
    Notifications,
    NotificationsUnavailable,
    close_notifications,
    get_notifications,
    invitation_email,
)
from review_service.clients.users import Contact, UsersUnavailable
from review_service.config import settings

EVENT = UUID("8b2e4f10-1c3d-4e5f-a6b7-c8d9e0f1a2b3")
USER = UUID("550e8400-e29b-41d4-a716-446655440000")
SENDER = "DCN Reviews <reviews@dcn.test>"
TOKEN = "test-mailtrap-token"
URL = f"https://dcn.test/events?event={EVENT}"
EMAIL = Email(
    to_name="Ana Lima", to_email="ana@example.org", subject="Hi", text="Body", category="c"
)


# ---------------------------------------------------------------- Mailtrap


def mailtrap(handler, sandbox_id: str | None = None, region: Region = "eu") -> MailtrapSender:
    return MailtrapSender(
        TOKEN, SENDER, sandbox_id, region=region, transport=httpx.MockTransport(handler)
    )


def accepted(seen: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"success": True, "message_ids": ["m-1"]})

    return handler


async def test_sends_through_email_sending_in_the_eu_by_default() -> None:
    seen: list[httpx.Request] = []

    await MailtrapSender(TOKEN, SENDER, transport=httpx.MockTransport(accepted(seen))).send(EMAIL)

    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == "https://send.api.eu.mailtrap.io/api/send"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {
        "from": {"email": "reviews@dcn.test", "name": "DCN Reviews"},
        "to": [{"email": "ana@example.org", "name": "Ana Lima"}],
        "subject": "Hi",
        "text": "Body",
        "category": "c",
    }


@pytest.mark.parametrize(
    ("region", "sandbox_id", "url"),
    [
        ("eu", None, "https://send.api.eu.mailtrap.io/api/send"),
        ("eu", "2564102", "https://sandbox.api.eu.mailtrap.io/api/send/2564102"),
        ("global", None, "https://send.api.mailtrap.io/api/send"),
        ("global", "2564102", "https://sandbox.api.mailtrap.io/api/send/2564102"),
    ],
)
async def test_the_region_and_sandbox_pick_the_url(
    region: Region, sandbox_id: str | None, url: str
) -> None:
    seen: list[httpx.Request] = []

    await mailtrap(accepted(seen), sandbox_id, region).send(EMAIL)

    assert str(seen[0].url) == send_url(region, sandbox_id) == url


@pytest.mark.parametrize("region", ["eu", "global"])
async def test_a_401_points_at_the_region(region: Region) -> None:
    response = httpx.Response(401, json={"errors": ["Unauthorized"]})

    with pytest.raises(EmailUnavailable, match=f"is MAILTRAP_REGION={region} the account's"):
        await mailtrap(lambda _: response, region=region).send(EMAIL)


async def test_without_names_only_the_addresses_are_sent() -> None:
    seen: list[httpx.Request] = []
    sender = MailtrapSender(
        TOKEN, "reviews@dcn.test", transport=httpx.MockTransport(accepted(seen))
    )

    await sender.send(Email(to_name="", to_email="a@b.org", subject="s", text="t"))

    body = json.loads(seen[0].content)
    assert body["from"] == {"email": "reviews@dcn.test"}
    assert body["to"] == [{"email": "a@b.org"}]
    assert "category" not in body


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(401, json={"errors": ["Unauthorized"]}), id="wrong-token"),
        pytest.param(
            httpx.Response(400, json={"errors": ["from: domain is not verified"]}), id="refused"
        ),
        pytest.param(httpx.Response(422, json={"errors": {"to": ["is invalid"]}}), id="invalid"),
        pytest.param(httpx.Response(429, json={"error": "Too many requests"}), id="rate-limit"),
        pytest.param(httpx.Response(500, text="<html>oops</html>"), id="down"),
        pytest.param(httpx.Response(502, json=["bad gateway"]), id="a-list"),
    ],
)
async def test_an_answer_other_than_success_is_unavailable(response: httpx.Response) -> None:
    with pytest.raises(EmailUnavailable, match=f"Mailtrap answered {response.status_code}"):
        await mailtrap(lambda _: response).send(EMAIL)


async def test_errors_are_logged_without_the_address(caplog: pytest.LogCaptureFixture) -> None:
    response = httpx.Response(422, json={"errors": ["'ana@example.org' is not allowed"]})

    with caplog.at_level(logging.WARNING), pytest.raises(EmailUnavailable) as raised:
        await mailtrap(lambda _: response).send(EMAIL)

    assert "Mailtrap answered 422: '<address>' is not allowed" in caplog.text
    assert "ana@example.org" not in caplog.text
    assert "ana@example.org" not in str(raised.value)
    assert "ana@example.org" not in repr(EMAIL)


async def test_connection_error_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(EmailUnavailable, match="ConnectError"):
        await mailtrap(handler).send(EMAIL)


@pytest.mark.parametrize(
    ("token", "sender", "missing"),
    [
        (None, SENDER, "MAILTRAP_API_TOKEN not set"),
        (TOKEN, "", "MAIL_FROM not set"),
        ("", None, "MAILTRAP_API_TOKEN and MAIL_FROM not set"),
    ],
)
async def test_without_settings_nothing_is_sent(
    token: str | None, sender: str | None, missing: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request without the settings")

    email = MailtrapSender(token, sender, transport=httpx.MockTransport(handler))

    with pytest.raises(EmailUnavailable, match=missing):
        await email.send(EMAIL)
    await email.aclose()


# ---------------------------------------------------------------- The invitation


def test_the_invitation_email() -> None:
    email = invitation_email(Contact("Ana Lima", "ana@example.org"), URL)

    assert (email.to_name, email.to_email) == ("Ana Lima", "ana@example.org")
    assert (email.subject, email.category) == (SUBJECT, CATEGORY)
    assert email.text.startswith("Hi Ana Lima,")
    assert URL in email.text


def test_without_a_link_the_email_says_to_open_the_app() -> None:
    email = invitation_email(Contact("Ana", "ana@example.org"), None)

    assert "http" not in email.text
    assert "Open the event in the app" in email.text


def test_a_name_with_line_breaks_stays_on_one_line() -> None:
    email = invitation_email(Contact("Ana\r\nBcc: x@evil.test", "a@b.org"), URL)

    assert email.to_name == "Ana Bcc: x@evil.test"


def test_without_a_name_the_greeting_still_reads() -> None:
    email = invitation_email(Contact("", "a@b.org"), None)

    assert email.text.startswith("Hi there,")
    assert email.to_name == ""


# ---------------------------------------------------------------- Users + Mailtrap


class FakeUsers:
    def __init__(self, contact: Contact | None | Exception) -> None:
        self.contact = contact
        self.calls: list[UUID] = []
        self.closed = False

    async def get_contact(self, user_id: UUID) -> Contact | None:
        self.calls.append(user_id)
        if isinstance(self.contact, Exception):
            raise self.contact
        return self.contact

    async def aclose(self) -> None:
        self.closed = True


class FakeSender(MailtrapSender):
    def __init__(self, sender: str | None = SENDER, error: Exception | None = None) -> None:
        super().__init__(TOKEN, sender)
        self.error = error
        self.sent: list[Email] = []

    async def send(self, email: Email) -> None:
        if self.error:
            raise self.error
        self.sent.append(email)


def notifications(users: FakeUsers, sender: FakeSender) -> Notifications:
    return Notifications(users, sender)  # type: ignore[arg-type]


async def test_emails_the_attendee_g4_names() -> None:
    users, sender = FakeUsers(Contact("Ana", "ana@example.org")), FakeSender()

    await notifications(users, sender).send_review_invitation(USER, EVENT, URL)

    assert users.calls == [USER]
    [sent] = sender.sent
    assert (sent.to_name, sent.to_email) == ("Ana", "ana@example.org")
    assert URL in sent.text


async def test_a_user_g4_does_not_have_is_no_such_user() -> None:
    sender = FakeSender()

    with pytest.raises(NoSuchUser):
        await notifications(FakeUsers(None), sender).send_review_invitation(USER, EVENT, URL)
    assert sender.sent == []


@pytest.mark.parametrize(
    ("users", "sender"),
    [
        pytest.param(FakeUsers(UsersUnavailable("Users answered 503")), FakeSender(), id="users"),
        pytest.param(
            FakeUsers(Contact("Ana", "a@b.org")),
            FakeSender(error=EmailUnavailable("Mailtrap answered 500")),
            id="mailtrap",
        ),
    ],
)
async def test_a_failure_of_either_is_unavailable(users: FakeUsers, sender: FakeSender) -> None:
    with pytest.raises(NotificationsUnavailable):
        await notifications(users, sender).send_review_invitation(USER, EVENT, URL)


async def test_without_mailtrap_g4_is_not_asked() -> None:
    users = FakeUsers(Contact("Ana", "a@b.org"))

    with pytest.raises(NotificationsUnavailable, match="MAIL_FROM not set"):
        await notifications(users, FakeSender(sender=None)).send_review_invitation(USER, EVENT)
    assert users.calls == []


async def test_built_once_from_the_settings_and_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "mailtrap_api_token", TOKEN)
    monkeypatch.setattr(settings, "mailtrap_sandbox_id", "42")
    monkeypatch.setattr(settings, "mailtrap_region", "global")
    monkeypatch.setattr(settings, "mail_from", SENDER)
    get_notifications.cache_clear()

    built = get_notifications()

    assert built is get_notifications()
    assert built.email.url == "https://sandbox.api.mailtrap.io/api/send/42"
    assert built.email.sender == SENDER
    assert built.email.missing == []
    await close_notifications()
    assert get_notifications.cache_info().currsize == 0
    await close_notifications()  # nothing left to close
