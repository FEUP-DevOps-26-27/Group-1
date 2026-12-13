"""Review invitations (WP5, report §5.3.2 and Flow C): a job in the API process, every 10 minutes.

Each run has two steps:

1. Invite. For each ENDED Event whose invite time has come (`invite_after`, 2 h after it ended)
   and whose invitations aren't done, ask Tickets (G3) who attended, insert one PENDING
   invitation per attendee and mark the Event `invites_done`, in one transaction. If Tickets
   doesn't answer, the Event is left as it is and tried again on the next run. Cancelled Events
   are never picked up, and the Event's promoter is not invited to review their own Event.
2. Send. For each PENDING invitation, ask Notifications (G4) to email the attendee and mark it
   SENT. An attendee who has reviewed the Event by then, or whose Event was cancelled meanwhile,
   is SKIPPED instead. If G4 doesn't accept it, the invitation stays PENDING with one more attempt
   and is tried again on the next run; after MAX_ATTEMPTS it is FAILED. While G4's circuit is open
   nothing is sent and nothing is counted: the run stops and the next one carries on.

One email per attendee per Event (NFR3): the primary key (event_id, user_id) inserts each attendee
once however often the job runs, and an invitation is locked while it is sent (SKIP LOCKED), so two
instances never send the same one. If we crash after G4 accepted an email but before marking it
SENT, the next run sends it again, with the same Idempotency-Key (clients/notifications.py).
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from itertools import batched
from typing import Protocol
from uuid import UUID

from sqlalchemy import exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from review_service.clients.notifications import NotificationsUnavailable, get_notifications_client
from review_service.clients.tickets import TicketsUnavailable, get_tickets_client
from review_service.config import settings
from review_service.db import SessionLocal
from review_service.models import (
    EventStatus,
    InvitationStatus,
    Review,
    ReviewableEvent,
    ReviewInvitation,
)

log = logging.getLogger(__name__)

Sessions = async_sessionmaker[AsyncSession]

MAX_ATTEMPTS = 3  # requests to G4 per invitation, the first one included (report §5.3.2)
BATCH_SIZE = 500  # Events, and then invitations, handled per run; the rest wait for the next one
INSERT_CHUNK = 1000  # attendees per INSERT, well under Postgres' limit on parameters


class Attendees(Protocol):
    """Who attended an Event: the Tickets client (G3), or a fake in the tests."""

    async def list_attendees(self, event_id: UUID) -> set[UUID]:
        """Raises `TicketsUnavailable` if Tickets can't say."""


class Mailer(Protocol):
    """Emails one invitation: the Notifications client (G4), or a fake in the tests."""

    async def send_review_invitation(
        self, user_id: UUID, event_id: UUID, review_url: str | None = None
    ) -> None:
        """Raises `NotificationsUnavailable` unless G4 accepted the email."""


class Outcome(StrEnum):
    """What a run did with one PENDING invitation."""

    SENT = "SENT"  # G4 accepted the email
    SKIPPED = "SKIPPED"  # not sent: the attendee reviewed first, or the Event was cancelled
    RETRYING = "RETRYING"  # G4 didn't accept it: tried again on the next run
    FAILED = "FAILED"  # G4 didn't accept it MAX_ATTEMPTS times: given up


@dataclass
class RunReport:
    """What one run did."""

    events: int = 0  # Events whose attendees were invited
    invited: int = 0  # invitations created for them
    outcomes: Counter[Outcome] = field(default_factory=Counter)
    stopped: list[str] = field(default_factory=list)  # why a step stopped early (circuit open)

    def log_summary(self) -> None:
        if not (self.events or self.outcomes or self.stopped):
            log.debug("Review invitations: nothing to do")
            return
        log.info(
            "Review invitations: Events invited %d (attendees %d); emails sent %d, skipped %d, "
            "to try again %d, failed %d%s",
            self.events,
            self.invited,
            self.outcomes[Outcome.SENT],
            self.outcomes[Outcome.SKIPPED],
            self.outcomes[Outcome.RETRYING],
            self.outcomes[Outcome.FAILED],
            "".join(f"; stopped early: {why}" for why in self.stopped),
        )


def review_url(frontend_url: str | None, event_id: UUID) -> str | None:
    """The page where the attendee reviews the Event (report §5.3.2); None without a frontend."""
    if not frontend_url:
        return None
    return f"{frontend_url.rstrip('/')}/events/{event_id}/review"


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
    tickets: Attendees
    notifications: Mailer
    frontend_url: str | None = None

    async def run_once(
        self, *, now: datetime | None = None, only: Collection[UUID] | None = None
    ) -> RunReport:
        """One run: invite the attendees of the due Events, then send the PENDING invitations.

        `only` restricts the run to those Events. The service never needs it; tests use it so
        they leave other people's rows in the shared dev database alone.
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
            try:
                attendees = await self.tickets.list_attendees(event_id)
            except TicketsUnavailable as exc:
                if not exc.attempted:  # Tickets' circuit is open: the rest would fail the same way
                    report.stopped.append(str(exc))
                    log.warning("Not inviting attendees this run: %s", exc)
                    return
                log.warning(
                    "Can't invite the attendees of Event %s yet, trying again next run: %s",
                    event_id,
                    exc,
                )
                continue
            invited = await self._create_invitations(event_id, attendees, now)
            if invited is not None:
                report.events += 1
                report.invited += invited

    async def _create_invitations(
        self, event_id: UUID, attendees: set[UUID], now: datetime
    ) -> int | None:
        """Insert a PENDING invitation per attendee and mark the Event done, in one transaction.

        Returns how many invitations are new, or None if the Event is no longer due: another
        instance is inviting it or already did, or it was cancelled meanwhile.
        """
        async with self.sessions.begin() as session:
            event = await session.scalar(
                select(ReviewableEvent)
                .where(ReviewableEvent.event_id == event_id)
                .with_for_update(skip_locked=True)
            )
            if event is None or not is_due(event, now):
                return None
            attendees = attendees - {event.promoter_user_id}  # not their own Event
            new = 0
            for chunk in batched(sorted(attendees), INSERT_CHUNK, strict=False):  # last: shorter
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
            event.invites_done = True
        log.info("Event %s: %d attendees to invite", event_id, new)
        return new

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

        for event_id, user_id in pending:
            try:
                outcome = await self._send_one(event_id, user_id)
            except NotificationsUnavailable as exc:  # nothing was sent: the circuit is open
                report.stopped.append(str(exc))
                log.warning("Not sending review invitations this run: %s", exc)
                return
            if outcome is not None:
                report.outcomes[outcome] += 1

    async def _send_one(self, event_id: UUID, user_id: UUID) -> Outcome | None:
        """Send one invitation, with its row locked until the outcome is committed.

        Returns None if another instance is sending it, or it isn't PENDING any more. Raises
        `NotificationsUnavailable` only when no request was sent; the row is unchanged then.
        """
        async with self.sessions.begin() as session:
            invitation = await session.scalar(
                select(ReviewInvitation)
                .where(ReviewInvitation.event_id == event_id, ReviewInvitation.user_id == user_id)
                .with_for_update(skip_locked=True)
            )
            if invitation is None or invitation.status != InvitationStatus.PENDING:
                return None

            reason = await _reason_to_skip(session, event_id, user_id)
            if reason is not None:
                invitation.status = InvitationStatus.SKIPPED
                log.info("Not inviting user %s for Event %s: %s", user_id, event_id, reason)
                return Outcome.SKIPPED

            try:
                await self.notifications.send_review_invitation(
                    user_id, event_id, review_url(self.frontend_url, event_id)
                )
            except NotificationsUnavailable as exc:
                if not exc.attempted:
                    raise
                invitation.attempts += 1
                if invitation.attempts < MAX_ATTEMPTS:
                    log.warning(
                        "Review invitation to user %s for Event %s failed (attempt %d of %d): %s",
                        user_id,
                        event_id,
                        invitation.attempts,
                        MAX_ATTEMPTS,
                        exc,
                    )
                    return Outcome.RETRYING
                invitation.status = InvitationStatus.FAILED
                log.error(
                    "Giving up on the review invitation to user %s for Event %s after %d "
                    "attempts: %s",
                    user_id,
                    event_id,
                    invitation.attempts,
                    exc,
                )
                return Outcome.FAILED

            invitation.attempts += 1
            invitation.status = InvitationStatus.SENT
            invitation.sent_at = datetime.now(UTC)
            log.info("Review invitation sent to user %s for Event %s", user_id, event_id)
            return Outcome.SENT


async def _reason_to_skip(session: AsyncSession, event_id: UUID, user_id: UUID) -> str | None:
    """Why the attendee shouldn't be emailed after all, or None to email them."""
    reviewed = exists().where(Review.event_id == event_id, Review.user_id == user_id)
    cancelled = exists().where(
        ReviewableEvent.event_id == event_id, ReviewableEvent.status != EventStatus.ENDED
    )
    has_reviewed, was_cancelled = (await session.execute(select(reviewed, cancelled))).one()
    if has_reviewed:
        return "already reviewed the Event or its Venue"
    if was_cancelled:
        return "the Event was cancelled"
    return None


def start() -> list[asyncio.Task[None]]:
    """Start the job as a task of the running event loop, if it's on and can reach both
    services."""
    if not settings.invitations_enabled:
        log.info("The review invitation job is switched off (INVITATIONS_ENABLED=false)")
        return []
    missing = [
        name
        for name, value in (
            ("TICKETS_URL", settings.tickets_url),
            ("NOTIFICATIONS_URL", settings.notifications_url),
        )
        if not value
    ]
    if missing:
        verb = "is" if len(missing) == 1 else "are"
        log.error(
            "%s %s not set, so the review invitation job is disabled: attendees of ended Events "
            "are not invited to review them.",
            " and ".join(missing),
            verb,
        )
        return []
    if not settings.frontend_url:
        log.warning("FRONTEND_URL is not set: review invitation emails carry no link to review")
    job = InvitationJob(
        SessionLocal, get_tickets_client(), get_notifications_client(), settings.frontend_url
    )
    log.info("Review invitations: a run every %.0f s", settings.invitations_interval_s)
    return [
        asyncio.create_task(
            job.run_forever(settings.invitations_interval_s), name="review-invitations"
        )
    ]
