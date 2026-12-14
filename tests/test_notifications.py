"""Unit tests of the invitation email: SMTP (a fake smtplib.SMTP), and G4's Users plus SMTP
together (fakes of both). No network."""

import smtplib
from email.message import EmailMessage
from uuid import UUID

import pytest

from review_service.clients import email as email_module
from review_service.clients.email import EmailUnavailable, SmtpSender
from review_service.clients.notifications import (
    SUBJECT,
    NoSuchUser,
    Notifications,
    NotificationsUnavailable,
    close_notifications,
    get_notifications,
    invitation_email,
    invitation_id,
)
from review_service.clients.users import Contact, UsersUnavailable
from review_service.config import settings

EVENT = UUID("8b2e4f10-1c3d-4e5f-a6b7-c8d9e0f1a2b3")
USER = UUID("550e8400-e29b-41d4-a716-446655440000")
SENDER = "DCN Reviews <reviews@dcn.test>"
URL = f"https://dcn.test/events?event={EVENT}"


# ---------------------------------------------------------------- SMTP


class FakeSMTP:
    """Records what SmtpSender does with smtplib.SMTP. `fail` raises at connect time."""

    instances: list[FakeSMTP] = []
    fail: Exception | None = None

    def __init__(self, host: str, port: int, timeout: float) -> None:
        if FakeSMTP.fail:
            raise FakeSMTP.fail
        self.address, self.timeout = (host, port), timeout
        self.calls: list[str] = []
        self.sent: list[EmailMessage] = []
        FakeSMTP.instances.append(self)

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("quit")

    def starttls(self, context: object) -> None:
        self.calls.append("starttls")

    def login(self, username: str, password: str) -> None:
        self.calls.append(f"login {username}")

    def send_message(self, message: EmailMessage) -> None:
        self.calls.append("send")
        self.sent.append(message)


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSMTP]:
    FakeSMTP.instances, FakeSMTP.fail = [], None
    monkeypatch.setattr(email_module.smtplib, "SMTP", FakeSMTP)
    return FakeSMTP


def message() -> EmailMessage:
    m = EmailMessage()
    m["Subject"] = "hello"
    m.set_content("hi")
    return m


async def test_sends_over_starttls_with_login(smtp: type[FakeSMTP]) -> None:
    sender = SmtpSender("smtp.test", 587, username="g1", password="pw", sender=SENDER, timeout=3.0)

    await sender.send(message())

    [conn] = smtp.instances
    assert (conn.address, conn.timeout) == (("smtp.test", 587), 3.0)
    assert conn.calls == ["starttls", "login g1", "send", "quit"]


async def test_plain_smtp_without_login_like_mailpit(smtp: type[FakeSMTP]) -> None:
    sender = SmtpSender("localhost", 1025, sender=SENDER, starttls=False)

    await sender.send(message())

    assert smtp.instances[0].calls == ["send", "quit"]


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(61, "Connection refused"),
        TimeoutError("timed out"),
        smtplib.SMTPRecipientsRefused({"x@y": (550, b"no such mailbox")}),
    ],
)
async def test_smtp_failures_are_unavailable(smtp: type[FakeSMTP], error: Exception) -> None:
    smtp.fail = error

    with pytest.raises(EmailUnavailable, match="SMTP localhost:1025 failed"):
        await SmtpSender("localhost", 1025, sender=SENDER).send(message())


@pytest.mark.parametrize(
    ("host", "sender", "missing"),
    [(None, SENDER, "SMTP_HOST not set"), ("smtp.test", None, "SMTP_FROM not set")],
)
async def test_without_settings_nothing_is_sent(
    smtp: type[FakeSMTP], host: str | None, sender: str | None, missing: str
) -> None:
    with pytest.raises(EmailUnavailable, match=missing):
        await SmtpSender(host, sender=sender).send(message())
    assert smtp.instances == []


# ---------------------------------------------------------------- The invitation


def test_the_invitation_email() -> None:
    m = invitation_email(SENDER, Contact("Ana Lima", "ana@example.org"), EVENT, USER, URL)

    assert m["From"] == SENDER
    assert m["To"] == "Ana Lima <ana@example.org>"
    assert m["Subject"] == SUBJECT
    assert m["Message-ID"] == f"<review-invitation.{invitation_id(EVENT, USER)}@dcn.test>"
    body = m.get_content()
    assert body.startswith("Hi Ana Lima,")
    assert URL in body


def test_without_a_frontend_the_email_has_no_link() -> None:
    m = invitation_email(SENDER, Contact("Ana", "ana@example.org"), EVENT, USER, None)

    assert "http" not in m.get_content()
    assert "Open the event in the app" in m.get_content()


def test_a_name_with_line_breaks_stays_on_one_line() -> None:
    m = invitation_email(SENDER, Contact("Ana\r\nBcc: x@evil.test", "a@b.org"), EVENT, USER, URL)

    assert m["To"] == '"Ana Bcc: x@evil.test" <a@b.org>'
    assert "Bcc" not in m  # no header of its own


def test_one_message_id_per_invitation() -> None:
    def message_id(event: UUID, user: UUID) -> str:
        return invitation_email(SENDER, Contact("", "a@b.org"), event, user, None)["Message-ID"]

    assert message_id(EVENT, USER) == message_id(EVENT, USER)  # every attempt
    assert message_id(EVENT, USER) != message_id(USER, EVENT)  # any other invitation


def test_without_a_name_the_greeting_still_reads() -> None:
    m = invitation_email(SENDER, Contact("", "a@b.org"), EVENT, USER, None)

    assert m.get_content().startswith("Hi there,")
    assert m["To"] == "a@b.org"


# ---------------------------------------------------------------- Users + SMTP


class FakeUsers:
    def __init__(self, contact: Contact | None | Exception) -> None:
        self.contact = contact
        self.calls: list[UUID] = []

    async def get_contact(self, user_id: UUID) -> Contact | None:
        self.calls.append(user_id)
        if isinstance(self.contact, Exception):
            raise self.contact
        return self.contact

    async def aclose(self) -> None:
        pass


class FakeSender(SmtpSender):
    def __init__(self, sender: str | None = SENDER, error: Exception | None = None) -> None:
        super().__init__("smtp.test", sender=sender)
        self.error = error
        self.sent: list[EmailMessage] = []

    async def send(self, message: EmailMessage) -> None:
        if self.error:
            raise self.error
        self.sent.append(message)


def notifications(users: FakeUsers, sender: FakeSender) -> Notifications:
    return Notifications(users, sender)  # type: ignore[arg-type]


async def test_emails_the_attendee_g4_names() -> None:
    users, sender = FakeUsers(Contact("Ana", "ana@example.org")), FakeSender()

    await notifications(users, sender).send_review_invitation(USER, EVENT, URL)

    assert users.calls == [USER]
    [sent] = sender.sent
    assert sent["To"] == "Ana <ana@example.org>"
    assert URL in sent.get_content()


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
            FakeSender(error=EmailUnavailable("SMTP failed")),
            id="smtp",
        ),
    ],
)
async def test_a_failure_of_either_is_unavailable(users: FakeUsers, sender: FakeSender) -> None:
    with pytest.raises(NotificationsUnavailable):
        await notifications(users, sender).send_review_invitation(USER, EVENT, URL)


async def test_without_smtp_g4_is_not_asked() -> None:
    users = FakeUsers(Contact("Ana", "a@b.org"))

    with pytest.raises(NotificationsUnavailable, match="SMTP_FROM not set"):
        await notifications(users, FakeSender(sender=None)).send_review_invitation(USER, EVENT)
    assert users.calls == []


async def test_built_once_from_the_settings_and_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    monkeypatch.setattr(settings, "smtp_port", 2525)
    monkeypatch.setattr(settings, "smtp_from", SENDER)
    get_notifications.cache_clear()

    built = get_notifications()

    assert built is get_notifications()
    assert (built.email.host, built.email.port, built.email.sender) == ("smtp.test", 2525, SENDER)
    await close_notifications()
    assert get_notifications.cache_info().currsize == 0
    await close_notifications()  # nothing left to close
