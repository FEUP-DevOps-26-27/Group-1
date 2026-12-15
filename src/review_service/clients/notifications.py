"""Emailing a review invitation (WP5, report §5.3.2), for the review invitation job (#29).

Two steps for each invitation:

1. G4's Users service gives the attendee's name and email address (clients/users.py). We never
   store the address (NFR5); it is fetched again for every email.
2. Mailtrap sends the email (clients/email.py).

Each of the two has its own circuit breaker (breaker.py, #28), with CIRCUIT_FAILURE_THRESHOLD and
CIRCUIT_OPEN_S.
"""

from functools import lru_cache
from uuid import UUID

from review_service.clients.breaker import CircuitBreaker, ServiceUnavailable
from review_service.clients.email import Email, EmailUnavailable, MailtrapSender
from review_service.clients.users import Contact, UsersClient, UsersUnavailable
from review_service.config import settings

SUBJECT = "How was the Event? Rate it in a minute"
CATEGORY = "Review invitation"  # groups these emails in Mailtrap's logs and stats


class NotificationsUnavailable(ServiceUnavailable):
    """The invitation wasn't sent: G4's Users service or Mailtrap failed. `attempted` is False if
    neither was asked (a setting is missing, or a circuit is open)."""


class NoSuchUser(Exception):
    """G4 has no such user (the account was deleted): there is nobody to invite."""


def invitation_email(to: Contact, review_url: str | None) -> Email:
    """The invitation for one attendee. Plain text, with the link to review the Event."""
    name = " ".join(to.name.split())  # one line: a name becomes part of the To header
    where = (
        f"Rate it, and its venue, from 1 to 5:\n\n{review_url}\n"
        if review_url
        else "Open the event in the app to rate it, and its venue, from 1 to 5.\n"
    )
    text = (
        f"Hi {name or 'there'},\n\n"
        "Thanks for coming to the Event. How was it? Your rating helps other people choose what "
        f"to go to next.\n\n{where}\n"
        "You get this email once, because you had a ticket for it.\n"
    )
    return Email(to_name=name, to_email=to.email, subject=SUBJECT, text=text, category=CATEGORY)


class Notifications:
    def __init__(self, users: UsersClient, email: MailtrapSender) -> None:
        self.users = users
        self.email = email

    async def send_review_invitation(
        self, user_id: UUID, event_id: UUID, review_url: str | None = None
    ) -> None:
        """Email the attendee an invitation to review the Event.

        Raises `NoSuchUser` if G4 doesn't know them any more, `NotificationsUnavailable` unless
        Mailtrap accepted the email.
        """
        # Before asking G4: there would be no way to send the email.
        if self.email.missing:
            missing = " and ".join(self.email.missing)
            raise NotificationsUnavailable(f"{missing} not set", attempted=False)
        if self.email.breaker.rejects():
            raise NotificationsUnavailable(
                f"{self.email.breaker.name} circuit is open: not calling it for now",
                attempted=False,
            )
        try:
            contact = await self.users.get_contact(user_id)
        except UsersUnavailable as exc:
            raise NotificationsUnavailable(str(exc), attempted=exc.attempted) from exc
        if contact is None:
            raise NoSuchUser(f"G4 has no user {user_id}")
        try:
            await self.email.send(invitation_email(contact, review_url))
        except EmailUnavailable as exc:
            raise NotificationsUnavailable(
                f"Event {event_id}: {exc}", attempted=exc.attempted
            ) from exc

    async def aclose(self) -> None:
        await self.users.aclose()
        await self.email.aclose()


@lru_cache
def get_notifications() -> Notifications:
    """Built once from the settings, and shared: so are the circuit breakers' states."""
    users = UsersClient(
        settings.users_url,
        settings.users_service_key,
        settings.users_timeout_s,
        breaker=circuit_breaker("G4 Users"),
    )
    email = MailtrapSender(
        settings.mailtrap_api_token,
        settings.mail_from,
        settings.mailtrap_sandbox_id,
        region=settings.mailtrap_region,
        timeout=settings.mail_timeout_s,
        breaker=circuit_breaker("Mailtrap"),
    )
    return Notifications(users, email)


def circuit_breaker(name: str) -> CircuitBreaker:
    return CircuitBreaker(
        name,
        failure_threshold=settings.circuit_failure_threshold,
        open_for=settings.circuit_open_s,
    )


async def close_notifications() -> None:
    """Close the shared clients if they were created; called from the app's lifespan."""
    if get_notifications.cache_info().currsize:
        await get_notifications().aclose()
        get_notifications.cache_clear()
