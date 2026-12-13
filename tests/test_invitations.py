"""The review invitation job (WP5, invitations.py), against the real dev database.

Tickets and G4 are fakes. Like test_dlq.py, each test has its own engine, every run is restricted
to the test's own Events (`only=`) with its own clock, and the rows are removed afterwards. The
test Events' invite time is in 2100, so a job running on the same database never touches them.
"""

import asyncio
import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from review_service import invitations
from review_service.clients.breaker import CircuitBreaker
from review_service.clients.notifications import NotificationsClient, NotificationsUnavailable
from review_service.clients.tickets import TicketsUnavailable
from review_service.config import settings, sqlalchemy_url
from review_service.invitations import InvitationJob, Outcome, RunReport
from review_service.models import EventStatus, Review, ReviewableEvent, ReviewInvitation, Target
from review_service.models import InvitationStatus as Status

T0 = datetime(2100, 1, 1, 12, 0, tzinfo=UTC)  # the test Events' invite time
LATER = T0 + timedelta(minutes=10)  # the next run


class FakeTickets:
    """Who attended each Event. `errors[event_id]` makes Tickets fail for that Event;
    `meanwhile` runs while Tickets is being asked."""

    def __init__(self) -> None:
        self.attendees: dict[UUID, set[UUID]] = {}
        self.errors: dict[UUID, TicketsUnavailable] = {}
        self.meanwhile: Callable[[UUID], None] = lambda _: None
        self.calls: list[UUID] = []

    async def list_attendees(self, event_id: UUID) -> set[UUID]:
        self.calls.append(event_id)
        self.meanwhile(event_id)
        if event_id in self.errors:
            raise self.errors[event_id]
        return self.attendees.get(event_id, set())


class FakeNotifications:
    """Accepts every email except those to `failing` users (503); sends none while
    `circuit_open`. `calls` records every email asked for."""

    def __init__(self) -> None:
        self.failing: set[UUID] = set()
        self.circuit_open = False
        self.delay = 0.0
        self.calls: list[tuple[UUID, UUID, str | None]] = []

    async def send_review_invitation(
        self, user_id: UUID, event_id: UUID, review_url: str | None = None
    ) -> None:
        if self.circuit_open:
            raise NotificationsUnavailable("Notifications circuit is open", attempted=False)
        self.calls.append((user_id, event_id, review_url))
        await asyncio.sleep(self.delay)
        if user_id in self.failing:
            raise NotificationsUnavailable("Notifications answered 503")

    def emailed(self) -> list[UUID]:
        return [user_id for user_id, _, _ in self.calls]


class Harness:
    def __init__(self, db: Engine) -> None:
        self.db = db
        self.event_ids: set[UUID] = set()
        self.engine = create_async_engine(sqlalchemy_url(settings.database_url), poolclass=NullPool)
        self.tickets, self.notifications = FakeTickets(), FakeNotifications()
        sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.job = InvitationJob(sessions, self.tickets, self.notifications, "https://front.test")

    def event(
        self,
        *attendees: UUID,
        invite_after: datetime = T0,
        promoter: UUID | None = None,
        event_id: UUID | None = None,
    ) -> UUID:
        """An ended Event, due at `invite_after`, that `attendees` attended."""
        event_id = event_id or uuid4()
        self.event_ids.add(event_id)
        self.tickets.attendees[event_id] = set(attendees)
        self._write(
            ReviewableEvent(
                event_id=event_id,
                promoter_user_id=promoter,
                status=EventStatus.ENDED,
                changed_at=invite_after,
                invite_after=invite_after,
            )
        )
        return event_id

    def review(self, user_id: UUID, event_id: UUID) -> None:
        self._write(
            Review(
                review_id=uuid4(),
                user_id=user_id,
                event_id=event_id,
                target=Target.EVENT,
                rating=5,
                created_at=datetime.now(UTC),
            )
        )

    def update_event(self, event_id: UUID, **values: Any) -> None:
        with Session(self.db) as session:
            session.execute(
                update(ReviewableEvent).where(ReviewableEvent.event_id == event_id).values(**values)
            )
            session.commit()

    def cancel(self, event_id: UUID) -> None:
        """What the consumer does on EventCancelled."""
        self.update_event(event_id, status=EventStatus.CANCELLED, invite_after=None)

    def run(self, now: datetime = T0) -> RunReport:
        return asyncio.run(self.job.run_once(now=now, only=self.event_ids))

    def invitations(self, event_id: UUID) -> dict[UUID, tuple[Status, int]]:
        """Each invited user's (status, attempts)."""
        query = select(
            ReviewInvitation.user_id, ReviewInvitation.status, ReviewInvitation.attempts
        ).where(ReviewInvitation.event_id == event_id)
        with Session(self.db) as session:
            return {user: (status, attempts) for user, status, attempts in session.execute(query)}

    def sent_at(self, event_id: UUID, user_id: UUID) -> datetime | None:
        with Session(self.db) as session:
            return session.get(ReviewInvitation, (event_id, user_id)).sent_at  # type: ignore[union-attr]

    def invites_done(self, event_id: UUID) -> bool:
        query = select(ReviewableEvent.invites_done).where(ReviewableEvent.event_id == event_id)
        with Session(self.db) as session:
            return session.scalars(query).one()

    def _write(self, row: object) -> None:
        with Session(self.db) as session:
            session.add(row)
            session.commit()

    def cleanup(self) -> None:
        asyncio.run(self.engine.dispose())
        with Session(self.db) as session:
            for column in (ReviewInvitation.event_id, Review.event_id, ReviewableEvent.event_id):
                session.execute(delete(column.class_).where(column.in_(self.event_ids)))
            session.commit()


@pytest.fixture
def h(db: Engine) -> Iterator[Harness]:
    harness = Harness(db)
    yield harness
    harness.cleanup()


def test_attendees_are_emailed_once_the_invite_time_comes(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(invitations, "INSERT_CHUNK", 1)  # one INSERT per attendee
    ana, rui = uuid4(), uuid4()
    event_id = h.event(ana, rui)

    assert h.run(now=T0 - timedelta(seconds=1)).events == 0  # not yet
    assert h.tickets.calls == []

    report = h.run()
    assert (report.events, report.invited, report.outcomes) == (1, 2, {Outcome.SENT: 2})
    assert h.invitations(event_id) == {ana: (Status.SENT, 1), rui: (Status.SENT, 1)}
    assert (ana, event_id, f"https://front.test/events/{event_id}/review") in h.notifications.calls
    assert h.invites_done(event_id)
    sent_at = h.sent_at(event_id, ana)
    assert sent_at is not None and datetime.now(UTC) - sent_at < timedelta(minutes=1)

    h.run(now=LATER)  # done: neither Tickets nor G4 is asked again
    assert (len(h.tickets.calls), len(h.notifications.calls)) == (1, 2)


def test_reviewers_the_promoter_and_cancelled_events_get_no_email(h: Harness) -> None:
    ana, rui, promoter = uuid4(), uuid4(), uuid4()
    event_id = h.event(ana, rui, promoter, promoter=promoter)
    h.review(ana, event_id)
    cancelled = h.event(uuid4())
    h.cancel(cancelled)
    h.review(rui, cancelled)  # a review of another Event doesn't count

    h.run()

    assert h.invitations(event_id) == {ana: (Status.SKIPPED, 0), rui: (Status.SENT, 1)}
    assert h.notifications.emailed() == [rui]
    assert h.tickets.calls == [event_id]  # the cancelled Event is never picked up


def test_an_event_tickets_fails_on_is_tried_again_next_run(h: Harness) -> None:
    ana = uuid4()
    broken = h.event(ana, invite_after=T0 - timedelta(minutes=1))  # asked first
    fine = h.event(uuid4())
    h.tickets.errors[broken] = TicketsUnavailable("Tickets answered 503")

    assert h.run().events == 1  # the other Event isn't held up
    assert (h.invites_done(broken), h.invites_done(fine)) == (False, True)

    del h.tickets.errors[broken]
    h.run(now=LATER)
    assert h.invitations(broken) == {ana: (Status.SENT, 1)}


def test_while_tickets_circuit_is_open_the_run_stops_inviting(h: Harness) -> None:
    # The newer Event comes first both as inserted and by id: only ORDER BY invite_after puts
    # the oldest first.
    newer_id, oldest_id = sorted((uuid4(), uuid4()))
    h.event(uuid4(), event_id=newer_id)
    first = h.event(uuid4(), invite_after=T0 - timedelta(minutes=1), event_id=oldest_id)
    h.tickets.errors[first] = TicketsUnavailable("circuit open", attempted=False)

    assert h.run().stopped == ["circuit open"]
    assert h.tickets.calls == [first]


@pytest.mark.parametrize("meanwhile", ["cancelled", "invited by another instance"])
def test_an_event_that_changed_while_tickets_was_asked_is_left_alone(
    h: Harness, meanwhile: str
) -> None:
    """The row is read again, under a lock, before anything is written."""
    event_id = h.event(uuid4())
    if meanwhile == "cancelled":
        h.tickets.meanwhile = h.cancel
    else:
        h.tickets.meanwhile = lambda e: h.update_event(e, invites_done=True)

    assert h.run().events == 0
    assert h.invitations(event_id) == {}


@pytest.mark.parametrize("locked", ["event", "invitation"])
def test_a_row_another_instance_is_working_on_is_skipped_not_waited_for(
    h: Harness, locked: str
) -> None:
    """SKIP LOCKED: the other instance may hold an invitation for seconds, while G4 answers."""
    ana = uuid4()
    event_id = h.event(ana)
    if locked == "invitation":
        h.notifications.circuit_open = True
        h.run()  # invited, not sent: PENDING
        h.notifications.circuit_open = False
    row = (ReviewableEvent, event_id) if locked == "event" else (ReviewInvitation, (event_id, ana))

    with Session(h.db) as other_instance:
        other_instance.get(*row, with_for_update=True)
        run = h.job.run_once(now=LATER, only=h.event_ids)
        report = asyncio.run(asyncio.wait_for(run, timeout=5))

    assert (report.events, report.outcomes) == (0, {})


def test_a_refused_email_is_tried_on_the_next_runs_three_attempts_in_all(h: Harness) -> None:
    ana, rui = uuid4(), uuid4()
    event_id = h.event(ana, rui)
    h.notifications.failing = {ana}

    outcomes = [h.run(now=T0 + timedelta(minutes=10 * n)).outcomes for n in range(4)]

    assert outcomes == [
        {Outcome.SENT: 1, Outcome.RETRYING: 1},  # Rui isn't held up by Ana
        {Outcome.RETRYING: 1},
        {Outcome.FAILED: 1},
        {},  # never a 4th attempt
    ]
    assert h.invitations(event_id) == {ana: (Status.FAILED, 3), rui: (Status.SENT, 1)}


def test_while_g4s_circuit_is_open_no_attempt_is_counted(h: Harness) -> None:
    ana = uuid4()
    event_id = h.event(ana)
    h.notifications.circuit_open = True

    report = h.run()
    assert (report.outcomes, report.stopped) == ({}, ["Notifications circuit is open"])
    assert h.invitations(event_id) == {ana: (Status.PENDING, 0)}

    h.notifications.circuit_open = False
    h.run(now=LATER)
    assert h.invitations(event_id) == {ana: (Status.SENT, 1)}


@pytest.mark.parametrize(
    ("meanwhile", "status"),
    [("reviewed", Status.SKIPPED), ("cancelled", Status.SKIPPED), ("moved", Status.PENDING)],
    ids=["reviewed", "cancelled", "invite-time-moved-later"],  # G2 sent EventCompleted again
)
def test_a_pending_invitation_that_is_no_longer_due_is_not_sent(
    h: Harness, meanwhile: str, status: Status
) -> None:
    ana = uuid4()
    event_id = h.event(ana)
    h.notifications.failing = {ana}
    h.run()  # attempt 1 fails
    if meanwhile == "reviewed":
        h.review(ana, event_id)
    elif meanwhile == "cancelled":
        h.cancel(event_id)
    else:
        h.update_event(event_id, invite_after=T0 + timedelta(hours=1))

    h.notifications.failing = set()
    h.run(now=LATER)

    assert h.invitations(event_id) == {ana: (status, 1)}
    assert len(h.notifications.calls) == 1


def test_inviting_an_event_again_never_duplicates_an_invitation(h: Harness) -> None:
    """The primary key: one invitation per user per Event, even if the Event is invited twice
    (here someone reset invites_done by hand)."""
    ana, rui = uuid4(), uuid4()
    event_id = h.event(ana)
    h.run()
    h.update_event(event_id, invites_done=False)
    h.tickets.attendees[event_id] = {ana, rui}

    assert h.run(now=LATER).invited == 1  # only Rui is new
    assert h.notifications.emailed() == [ana, rui]  # Ana still once


def test_a_run_handles_a_batch_and_the_next_run_carries_on(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(invitations, "BATCH_SIZE", 2)
    ana = uuid4()  # invited to three Events: each invitation is its own
    events = [h.event(ana, invite_after=T0 - timedelta(minutes=n)) for n in range(3)]

    first, second = h.run(), h.run(now=LATER)

    assert (first.events, first.invited, first.outcomes) == (2, 2, {Outcome.SENT: 2})
    assert (second.events, second.invited, second.outcomes) == (1, 1, {Outcome.SENT: 1})
    assert all(h.invitations(e) == {ana: (Status.SENT, 1)} for e in events)


def test_a_full_batch_never_starves_pending_invitations(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only PENDING invitations are picked, fewest attempts first: rows already handled, or
    that keep failing, don't fill the batch."""
    monkeypatch.setattr(invitations, "BATCH_SIZE", 1)
    reviewer, refused, fresh = sorted(uuid4() for _ in range(3))  # ties go by user_id
    event_id = h.event(reviewer, refused, fresh)
    h.review(reviewer, event_id)
    h.notifications.failing = {refused}

    outcomes = [h.run(now=T0 + timedelta(minutes=10 * n)).outcomes for n in range(3)]
    h.notifications.failing = set()
    h.run(now=T0 + timedelta(minutes=30))

    assert outcomes == [{Outcome.SKIPPED: 1}, {Outcome.RETRYING: 1}, {Outcome.SENT: 1}]
    assert h.invitations(event_id) == {
        reviewer: (Status.SKIPPED, 0),
        refused: (Status.SENT, 2),  # sent on its 2nd attempt
        fresh: (Status.SENT, 1),
    }


def test_two_runs_at_once_send_each_email_once(h: Harness) -> None:
    """Two instances of the service, say: the row locks keep them apart."""
    attendees = {uuid4() for _ in range(6)}
    h.event(*attendees)
    h.notifications.delay = 0.02  # so the runs interleave

    async def two_runs() -> None:
        await asyncio.gather(*(h.job.run_once(now=T0, only=h.event_ids) for _ in range(2)))

    asyncio.run(two_runs())

    assert sorted(h.notifications.emailed()) == sorted(attendees)


def test_with_the_real_g4_client_the_run_stops_once_its_circuit_opens(h: Harness) -> None:
    event_id = h.event(*(uuid4() for _ in range(4)))
    requests: list[httpx.Request] = []

    def g4_down(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503)

    h.job.notifications = NotificationsClient(
        "http://g4",
        transport=httpx.MockTransport(g4_down),
        breaker=CircuitBreaker("Notifications", failure_threshold=2),
    )

    report = h.run()

    assert (len(requests), len(report.stopped)) == (2, 1)  # then the circuit opened
    attempts = sorted(attempts for _, attempts in h.invitations(event_id).values())
    assert attempts == [0, 0, 1, 1]  # only the requests G4 received count


def test_a_run_as_in_production_without_only(h: Harness) -> None:
    """The queries the service really runs, inside one transaction that is rolled back, so nobody
    else's rows change. The Event is due in 1971: before anybody else's."""
    epoch = datetime(1971, 1, 1, tzinfo=UTC)
    ana, event_id = uuid4(), uuid4()
    h.tickets.attendees[event_id] = {ana}

    async def run_and_roll_back() -> RunReport:
        async with h.engine.connect() as connection:
            await connection.begin()
            sessions = async_sessionmaker(connection, join_transaction_mode="create_savepoint")
            async with sessions.begin() as session:
                session.add(
                    ReviewableEvent(
                        event_id=event_id,
                        status=EventStatus.ENDED,
                        changed_at=epoch,
                        invite_after=epoch,
                    )
                )
            report = await InvitationJob(sessions, h.tickets, h.notifications).run_once(now=epoch)
            await connection.rollback()
            return report

    report = asyncio.run(run_and_roll_back())

    assert h.tickets.calls == [event_id]  # nothing else is due in 1971
    assert (report.events, h.notifications.emailed()) == (1, [ana])


# ---- Running the job ----------------------------------------------------------------------------


def test_review_url() -> None:
    event_id = uuid4()
    assert invitations.review_url("https://f.test/", event_id) == (
        f"https://f.test/events/{event_id}/review"
    )
    assert invitations.review_url(None, event_id) is None  # no FRONTEND_URL: no link


async def test_a_run_gives_both_steps_the_same_utc_clock_and_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[datetime, object]] = []

    async def step(self: InvitationJob, report: RunReport, now: datetime, only: object) -> None:
        seen.append((now, only))

    monkeypatch.setattr(InvitationJob, "_invite_due_events", step)
    monkeypatch.setattr(InvitationJob, "_send_pending", step)
    scope = {uuid4()}
    await InvitationJob(None, None, None).run_once(only=scope)  # type: ignore[arg-type]

    (invite_now, invite_only), (send_now, send_only) = seen
    assert invite_now is send_now and invite_only is send_only is scope
    assert datetime.now(UTC) - invite_now < timedelta(seconds=5)  # aware: comparable with the DB


async def test_the_job_logs_each_run_and_survives_a_failed_one(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    reports: list[RunReport | Exception] = [
        ConnectionError("database unreachable"),
        RunReport(events=1, invited=2),
        RunReport(),  # nothing to do: not logged at INFO
    ]
    done = asyncio.Event()

    async def run_once(self: InvitationJob) -> RunReport:
        report = reports.pop(0)
        if not reports:
            done.set()
        if isinstance(report, Exception):
            raise report
        return report

    monkeypatch.setattr(InvitationJob, "run_once", run_once)
    job = InvitationJob(None, None, None)  # type: ignore[arg-type]
    with caplog.at_level(logging.INFO, logger="review_service.invitations"):
        task = asyncio.create_task(job.run_forever(interval=0))
        await asyncio.wait_for(done.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert [record.levelname for record in caplog.records] == ["ERROR", "INFO"]
    assert "Events invited 1 (attendees 2)" in caplog.records[1].getMessage()


@pytest.mark.parametrize(
    ("enabled", "notifications_url", "frontend_url", "starts"),
    [
        (True, "http://g4", "https://front.test", True),
        (True, "http://g4", None, True),  # warns: the emails have no link
        (False, "http://g4", "https://front.test", False),
        (True, None, "https://front.test", False),
    ],
    ids=["configured", "no-FRONTEND_URL", "switched-off", "no-NOTIFICATIONS_URL"],
)
async def test_the_job_starts_only_when_on_and_configured(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    notifications_url: str | None,
    frontend_url: str | None,
    starts: bool,
) -> None:
    started: list[tuple[InvitationJob, float]] = []

    async def run_forever(self: InvitationJob, interval: float) -> None:
        started.append((self, interval))

    monkeypatch.setattr(settings, "invitations_enabled", enabled)
    monkeypatch.setattr(settings, "tickets_url", "http://tickets")
    monkeypatch.setattr(settings, "notifications_url", notifications_url)
    monkeypatch.setattr(settings, "frontend_url", frontend_url)
    monkeypatch.setattr(invitations, "get_tickets_client", FakeTickets)
    monkeypatch.setattr(invitations, "get_notifications_client", FakeNotifications)
    monkeypatch.setattr(InvitationJob, "run_forever", run_forever)

    tasks = invitations.start()
    await asyncio.gather(*tasks)

    assert len(tasks) == len(started) == (1 if starts else 0)
    for job, interval in started:
        assert (job.sessions, job.frontend_url) == (invitations.SessionLocal, frontend_url)
        assert isinstance(job.tickets, FakeTickets)
        assert isinstance(job.notifications, FakeNotifications)
        assert interval == settings.invitations_interval_s
