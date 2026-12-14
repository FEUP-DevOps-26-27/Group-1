"""Emailing a review invitation (WP5, report §5.3.2), for the review invitation job (#29).

The report planned to ask a G4 Notifications service to email the attendee, but G4's platform has
none. So the email is sent here, in two steps:

1. G4's Users service gives the attendee's name and email address (clients/users.py). We never
   store the address (NFR5); it is fetched again for every email.
2. Our SMTP server sends the email (clients/email.py).

The email's Message-ID is the same every time one invitation is sent, so if we crash after the
SMTP server accepted it but before the invitation is marked SENT, the copy the next run sends has
the same Message-ID, which mail clients that drop duplicates (Gmail) recognise.
"""

from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from functools import lru_cache
from uuid import UUID, uuid5

from review_service.clients.email import EmailUnavailable, SmtpSender
from review_service.clients.users import Contact, UsersClient, UsersUnavailable
from review_service.config import settings

SUBJECT = "How was the Event? Rate it in a minute"


class NotificationsUnavailable(Exception):
    """The invitation wasn't sent: G4's Users service or our SMTP server failed."""


class NoSuchUser(Exception):
    """G4 has no such user (the account was deleted): there is nobody to invite."""


def invitation_id(event_id: UUID, user_id: UUID) -> UUID:
    """One id per invitation: the same for every attempt, different for every other one."""
    return uuid5(event_id, str(user_id))


def invitation_email(
    sender: str, to: Contact, event_id: UUID, user_id: UUID, review_url: str | None
) -> EmailMessage:
    """The invitation for one attendee. Plain text, with the link to review the Event."""
    name = " ".join(to.name.split())  # one line: a header can't hold a line break
    domain = parseaddr(sender)[1].rpartition("@")[2] or "localhost"
    message = EmailMessage()
    message["From"] = sender
    message["To"] = formataddr((name, to.email))
    message["Subject"] = SUBJECT
    message["Message-ID"] = f"<review-invitation.{invitation_id(event_id, user_id)}@{domain}>"
    where = (
        f"Rate it, and its venue, from 1 to 5:\n\n{review_url}\n"
        if review_url
        else "Open the event in the app to rate it, and its venue, from 1 to 5.\n"
    )
    message.set_content(
        f"Hi {name or 'there'},\n\n"
        "Thanks for coming to the Event. How was it? Your rating helps other people choose what "
        f"to go to next.\n\n{where}\n"
        "You get this email once, because you had a ticket for it.\n"
    )
    return message


class Notifications:
    def __init__(self, users: UsersClient, email: SmtpSender) -> None:
        self.users = users
        self.email = email

    async def send_review_invitation(
        self, user_id: UUID, event_id: UUID, review_url: str | None = None
    ) -> None:
        """Email the attendee an invitation to review the Event.

        Raises `NoSuchUser` if G4 doesn't know them any more, `NotificationsUnavailable` unless
        the SMTP server accepted the email.
        """
        if self.email.missing:  # before asking G4: there would be no way to send it
            raise NotificationsUnavailable(f"{' and '.join(self.email.missing)} not set")
        try:
            contact = await self.users.get_contact(user_id)
        except UsersUnavailable as exc:
            raise NotificationsUnavailable(str(exc)) from exc
        if contact is None:
            raise NoSuchUser(f"G4 has no user {user_id}")
        assert self.email.sender
        message = invitation_email(self.email.sender, contact, event_id, user_id, review_url)
        try:
            await self.email.send(message)
        except EmailUnavailable as exc:
            raise NotificationsUnavailable(str(exc)) from exc

    async def aclose(self) -> None:
        await self.users.aclose()


@lru_cache
def get_notifications() -> Notifications:
    """Built once from the settings, and shared."""
    users = UsersClient(settings.users_url, settings.users_service_key, settings.users_timeout_s)
    email = SmtpSender(
        settings.smtp_host,
        settings.smtp_port,
        username=settings.smtp_username,
        password=settings.smtp_password,
        sender=settings.smtp_from,
        starttls=settings.smtp_starttls,
        timeout=settings.smtp_timeout_s,
    )
    return Notifications(users, email)


async def close_notifications() -> None:
    """Close the shared clients if they were created; called from the app's lifespan."""
    if get_notifications.cache_info().currsize:
        await get_notifications().aclose()
        get_notifications.cache_clear()
