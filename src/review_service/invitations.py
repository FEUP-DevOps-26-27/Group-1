"""Review invitations (WP5, #29, report Flow C): a job in the API process, every minute.

Each run has two steps:

1. Invite. For each ENDED Event whose invite time has come (`invite_after`, INVITATIONS_DELAY_MIN
   after it ended, 5 minutes by default, set by WP3's consumer) and whose invitations aren't done,
   its attendees (`ticket_holders`, #26), except its promoter, each get a PENDING invitation, and
   the Event is marked `invites_done`, in one transaction. Cancelled Events are never picked up.
2. Send. Each PENDING invitation is emailed (clients/notifications.py, #27) and marked SENT. It is
   SKIPPED instead when the attendee has reviewed the Event by then, the Event was cancelled
   meanwhile, or G4 no longer has the user. A failed email stays PENDING and is tried again on the
   next run, MAX_ATTEMPTS times in all; then it is SKIPPED too. When G4's Users service or
   Mailtrap is down, its circuit breaker opens (clients/breaker.py, #28): the run stops, and the
   invitations wait for the next run without using an attempt.

Nobody is emailed more than `max_age` (INVITATIONS_MAX_AGE_DAYS, 7 days) after an Event's invite
time: an Event found later than that, say because the job was off, is marked done without
invitations, and a PENDING invitation that old is SKIPPED.

One email per attendee per Event (NFR3): the primary key (event_id, user_id) inserts each attendee
once however often the job runs, and an invitation stays locked while it is sent (SKIP LOCKED), so
two instances never send the same one.
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import batched
from typing import Protocol
from uuid import UUID

from sqlalchemy import exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from review_service.clients.notifications import (
    NoSuchUser,
    NotificationsUnavailable,
    get_notifications,
)
from review_service.config import settings
from review_service.db import SessionLocal
from review_service.models import (
    EventStatus,
    InvitationStatus,
    Review,
    ReviewableEvent,
    ReviewInvitation,
)
from review_service.ticket_holders.handler import attendees

log = logging.getLogger(__name__)

Sessions = async_sessionmaker[AsyncSession]

MAX_ATTEMPTS = 3  # emails per invitation, the first one included (report §5.3.2)
BATCH_SIZE = 500  # Events, and then invitations, handled per run; the rest wait for the next one
INSERT_CHUNK = 1000  # invitations per INSERT, well under Postgres' limit on parameters
MAX_AGE = timedelta(days=7)  # no email later than this after an Event's invite time


class Mailer(Protocol):
    """Emails one invitation: `Notifications` (clients/notifications.py), or a fake in the tests."""

    async def send_review_invitation(
        self, user_id: UUID, event_id: UUID, review_url: str | None = None
    ) -> None:
        """Raises `NoSuchUser`, or `NotificationsUnavailable` unless the email was accepted."""


class Outcome(StrEnum):
    """What a run did with one PENDING invitation."""

    SENT = "SENT"  # emailed
    SKIPPED = "SKIPPED"  # not emailed: reviewed first, Event cancelled, or no such user at G4
    RETRYING = "RETRYING"  # the email failed: tried again on the next run
    GAVE_UP = "GAVE_UP"  # the email failed MAX_ATTEMPTS times: SKIPPED


@dataclass
class RunReport:
    """What one run did."""

    events: int = 0  # Events whose attendees were invited
    invited: int = 0  # invitations created for them
    too_old: int = 0  # Events found more than max_age after their invite time: nobody invited
    outcomes: Counter[Outcome] = field(default_factory=Counter)
    waiting: int = 0  # invitations left for the next run: a service's circuit is open

    def log_summary(self) -> None:
        if not (self.events or self.too_old or self.outcomes or self.waiting):
            log.debug("Review invitations: nothing to do")
            return
        log.info(
            "Review invitations: Events invited %d (attendees %d), too old to invite %d; emails "
            "sent %d, skipped %d, to try again %d, given up %d, waiting for the next run %d",
            self.events,
            self.invited,
            self.too_old,
            self.outcomes[Outcome.SENT],
            self.outcomes[Outcome.SKIPPED],
            self.outcomes[Outcome.RETRYING],
            self.outcomes[Outcome.GAVE_UP],
            self.waiting,
        )


def review_link(template: str | None, event_id: UUID) -> str | None:
    """REVIEW_LINK with the Event's id in place of `{eventId}`; None without a template."""
    if not template:
        return None
    return template.replace("{eventId}", str(event_id))


def is_due(event: ReviewableEvent, now: datetime) -> bool:
    """The same condition as the query in `_invite_due_events`."""
    return (
        event.status == EventStatus.ENDED
        and event.invite_after is not None
        and event.invite_after <= now
        and not event.invites_done
    )


@dataclass
class InvitationJob:
    sessions: Sessions
    notifications: Mailer
    link: str | None = None  # REVIEW_LINK
    max_age: timedelta = MAX_AGE  # INVITATIONS_MAX_AGE_DAYS

    async def run_once(
        self, *, now: datetime | None = None, only: Collection[UUID] | None = None
    ) -> RunReport:
        """One run: invite the attendees of the due Events, then send the PENDING invitations.

        `only` restricts the run to those Events: the tests and scripts/invite_now.py use it, the
        service never does.
        """
        now = now or datetime.now(UTC)
        report = RunReport()
        await self._invite_due_events(report, now, only)
        await self._send_pending(report, now, only)
        return report

    async def run_forever(self, interval: float) -> None:
        """A run now, then one every `interval` seconds, until cancelled."""
        while True:
            try:
                report = await self.run_once()
            except Exception:
                log.exception("Review invitation run failed; trying again in %.0f s", interval)
            else:
                report.log_summary()
            await asyncio.sleep(interval)

    # ---- 1. Invite ----------------------------------------------------------------------------

    async def _invite_due_events(
        self, report: RunReport, now: datetime, only: Collection[UUID] | None
    ) -> None:
        query = (
            select(ReviewableEvent.event_id)
            .where(
                ReviewableEvent.status == EventStatus.ENDED,
                ReviewableEvent.invite_after <= now,
                ReviewableEvent.invites_done.is_(False),
            )
            .order_by(ReviewableEvent.invite_after)
            .limit(BATCH_SIZE)
        )
        if only is not None:
            query = query.where(ReviewableEvent.event_id.in_(only))
        async with self.sessions() as session:
            due = (await session.scalars(query)).all()

        for event_id in due:
            await self._invite(report, event_id, now)

    async def _invite(self, report: RunReport, event_id: UUID, now: datetime) -> None:
        """Insert a PENDING invitation per attendee and mark the Event done, in one transaction.

        Nothing happens if the Event is no longer due: another instance is inviting it or already
        did, or it was cancelled meanwhile. An Event more than `max_age` past its invite time is
        marked done without invitations.
        """
        async with self.sessions.begin() as session:
            event = await session.scalar(
                select(ReviewableEvent)
                .where(ReviewableEvent.event_id == event_id)
                .with_for_update(skip_locked=True)
            )
            if event is None or not is_due(event, now):
                return
            event.invites_done = True
            assert event.invite_after is not None  # is_due
            if event.invite_after < now - self.max_age:
                report.too_old += 1
                log.info(
                    "Event %s: its invite time was more than %s ago, so nobody is invited",
                    event_id,
                    self.max_age,
                )
                return
            users = set(await attendees(session, event_id)) - {event.promoter_user_id}
            new = 0
            for chunk in batched(sorted(users), INSERT_CHUNK, strict=False):  # last: shorter
                rows = [
                    {"event_id": event_id, "user_id": user_id, "status": InvitationStatus.PENDING}
                    for user_id in chunk
                ]
                result = await session.execute(
                    insert(ReviewInvitation)
                    .values(rows)
                    .on_conflict_do_nothing()  # invited before: once per user per Event
                    .returning(ReviewInvitation.user_id)
                )
                new += len(result.all())
        report.events += 1
        report.invited += new
        log.info("Event %s: %d attendee(s) to invite", event_id, new)

    # ---- 2. Send ------------------------------------------------------------------------------

    async def _send_pending(
        self, report: RunReport, now: datetime, only: Collection[UUID] | None
    ) -> None:
        query = (
            select(ReviewInvitation.event_id, ReviewInvitation.user_id)
            .join(ReviewableEvent, ReviewableEvent.event_id == ReviewInvitation.event_id)
            .where(
                ReviewInvitation.status == InvitationStatus.PENDING,
                # The Event's invite time has come (it moves if G2 sends EventCompleted again),
                # or the Event was cancelled since, and `_send_one` skips the invitation.
                or_(
                    ReviewableEvent.invite_after <= now,
                    ReviewableEvent.status != EventStatus.ENDED,
                ),
            )
            # Fewest attempts first, so invitations that keep failing don't hold up new ones.
            .order_by(
                ReviewInvitation.attempts, ReviewInvitation.event_id, ReviewInvitation.user_id
            )
            .limit(BATCH_SIZE)
        )
        if only is not None:
            query = query.where(ReviewInvitation.event_id.in_(only))
        async with self.sessions() as session:
            pending = (await session.execute(query)).all()

        for index, (event_id, user_id) in enumerate(pending):
            try:
                outcome = await self._send_one(event_id, user_id, now)
            except _NotCalled as exc:
                # A circuit is open: the next invitations would fail the same way, at once.
                report.waiting = len(pending) - index
                log.warning(
                    "Review invitations stopped until the next run: %s. %d invitation(s) wait, "
                    "with no attempt used",
                    exc,
                    report.waiting,
                )
                break
            except Exception:  # a bug with one invitation mustn't stop the others
                log.exception("Review invitation to user %s for Event %s failed", user_id, event_id)
                continue
            if outcome is not None:
                report.outcomes[outcome] += 1

    async def _send_one(self, event_id: UUID, user_id: UUID, now: datetime) -> Outcome | None:
        """Send one invitation, with its row locked until the outcome is committed.

        Returns None if another instance is sending it, or it isn't PENDING any more. Raises
        `_NotCalled`, with nothing changed, if neither service was asked (a circuit is open).
        """
        async with self.sessions.begin() as session:
            invitation = await session.scalar(
                select(ReviewInvitation)
                .where(ReviewInvitation.event_id == event_id, ReviewInvitation.user_id == user_id)
                .with_for_update(skip_locked=True)
            )
            if invitation is None or invitation.status != InvitationStatus.PENDING:
                return None

            reason = await _reason_to_skip(session, event_id, user_id, now - self.max_age)
            if reason is not None:
                invitation.status = InvitationStatus.SKIPPED
                log.info("Not inviting user %s for Event %s: %s", user_id, event_id, reason)
                return Outcome.SKIPPED

            try:
                await self.notifications.send_review_invitation(
                    user_id, event_id, review_link(self.link, event_id)
                )
            except NotificationsUnavailable as exc:
                if not exc.attempted:
                    raise _NotCalled(str(exc)) from exc  # rolls back: the attempt isn't counted
                return self._failed(invitation, exc)
            except NoSuchUser:
                invitation.attempts += 1
                invitation.status = InvitationStatus.SKIPPED
                log.info(
                    "Not inviting user %s for Event %s: G4 has no such user", user_id, event_id
                )
                return Outcome.SKIPPED

            invitation.attempts += 1
            invitation.status = InvitationStatus.SENT
            invitation.sent_at = datetime.now(UTC)
            log.info("Review invitation sent to user %s for Event %s", user_id, event_id)
            return Outcome.SENT

    @staticmethod
    def _failed(invitation: ReviewInvitation, exc: NotificationsUnavailable) -> Outcome:
        """Count the attempt that reached G4 or Mailtrap and failed; give up after the last."""
        invitation.attempts += 1
        if invitation.attempts < MAX_ATTEMPTS:
            log.warning(
                "Review invitation to user %s for Event %s failed (attempt %d of %d): %s",
                invitation.user_id,
                invitation.event_id,
                invitation.attempts,
                MAX_ATTEMPTS,
                exc,
            )
            return Outcome.RETRYING
        invitation.status = InvitationStatus.SKIPPED
        log.error(
            "Giving up on the review invitation to user %s for Event %s after %d attempts: %s",
            invitation.user_id,
            invitation.event_id,
            invitation.attempts,
            exc,
        )
        return Outcome.GAVE_UP


class _NotCalled(Exception):
    """Neither G4's Users service nor Mailtrap was asked: a circuit is open."""


async def _reason_to_skip(
    session: AsyncSession, event_id: UUID, user_id: UUID, oldest: datetime
) -> str | None:
    """Why the attendee shouldn't be emailed after all, or None to email them. `oldest` is the
    earliest invite time that is still emailed."""
    reviewed = exists().where(Review.event_id == event_id, Review.user_id == user_id)
    cancelled = exists().where(
        ReviewableEvent.event_id == event_id, ReviewableEvent.status != EventStatus.ENDED
    )
    too_old = exists().where(
        ReviewableEvent.event_id == event_id, ReviewableEvent.invite_after < oldest
    )
    has_reviewed, was_cancelled, is_too_old = (
        await session.execute(select(reviewed, cancelled, too_old))
    ).one()
    if has_reviewed:
        return "already reviewed the Event or its Venue"
    if was_cancelled:
        return "the Event was cancelled"
    if is_too_old:
        return "the Event's invite time was too long ago"
    return None


def missing_settings() -> list[str]:
    """The settings the emails need that aren't set (G4's Users service, Mailtrap)."""
    required = (
        ("USERS_URL", settings.users_url),
        ("USERS_SERVICE_KEY", settings.users_service_key),
        ("MAILTRAP_API_TOKEN", settings.mailtrap_api_token),
        ("MAIL_FROM", settings.mail_from),
    )
    return [name for name, value in required if not value]


def start() -> list[asyncio.Task[None]]:
    """Start the job as a task of the running event loop, if it's on and can send emails.

    Without the email settings it doesn't start at all, so no attempt is used up: the Events wait,
    and are invited once the settings are there.
    """
    if not settings.invitations_enabled:
        log.info("The review invitation job is switched off (INVITATIONS_ENABLED=false)")
        return []
    missing = missing_settings()
    if missing:
        log.error(
            "%s not set, so the review invitation job is off: attendees of ended Events are not "
            "invited to review them yet.",
            ", ".join(missing),
        )
        return []
    if not settings.review_link:
        log.warning("REVIEW_LINK is not set: review invitation emails carry no link")
    job = InvitationJob(
        SessionLocal,
        get_notifications(),
        settings.review_link,
        timedelta(days=settings.invitations_max_age_days),
    )
    log.info(
        "Review invitations: a run every %.0f s, up to %g days after an Event's invite time",
        settings.invitations_interval_s,
        settings.invitations_max_age_days,
    )
    return [
        asyncio.create_task(
            job.run_forever(settings.invitations_interval_s), name="review-invitations"
        )
    ]
