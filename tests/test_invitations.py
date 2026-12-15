"""The review invitation job (WP5, #29, invitations.py), against the database.

The email is a fake. Each test has its own engine, every run is restricted to the test's own Events
(`only=`) with its own clock, and the rows are removed afterwards. The test Events' invite time is
in 2100, so a job running on the same database never touches them.
"""

import asyncio
import logging
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from review_service import invitations
from review_service.clients.breaker import CircuitBreaker
from review_service.clients.email import MailtrapSender
from review_service.clients.notifications import (
    NoSuchUser,
    Notifications,
    NotificationsUnavailable,
)
from review_service.clients.users import UsersClient
from review_service.config import Settings, settings, sqlalchemy_url
from review_service.invitations import InvitationJob, Outcome, RunReport, review_link
from review_service.models import (
    EventStatus,
    Review,
    ReviewableEvent,
    ReviewInvitation,
    Target,
    TicketHolder,
    TicketStatus,
)
from review_service.models import InvitationStatus as Status

T0 = datetime(2100, 1, 1, 12, 0, tzinfo=UTC)  # the test Events' invite time
LATER = T0 + timedelta(minutes=10)  # the next run
LINK = "https://front.test/events?event={eventId}"


class FakeMailer:
    """Accepts every email, except to `failing` users (Mailtrap down), `unknown` users (deleted
    at G4) and `broken` users (a bug), and none while `circuit_open`. `calls` records every email
    asked for."""

    def __init__(self) -> None:
        self.circuit_open = False
        self.failing: set[UUID] = set()
        self.unknown: set[UUID] = set()
        self.broken: set[UUID] = set()
        self.delay = 0.0
        self.calls: list[tuple[UUID, UUID, str | None]] = []

    async def send_review_invitation(
        self, user_id: UUID, event_id: UUID, review_url: str | None = None
    ) -> None:
        self.calls.append((user_id, event_id, review_url))
        await asyncio.sleep(self.delay)
        if self.circuit_open:
            raise NotificationsUnavailable("G4 Users circuit is open", attempted=False)
        if user_id in self.unknown:
            raise NoSuchUser(f"G4 has no user {user_id}")
        if user_id in self.failing:
            raise NotificationsUnavailable("Mailtrap answered 503")
        if user_id in self.broken:
            raise RuntimeError("a bug")

    def emailed(self) -> list[UUID]:
        return [user_id for user_id, _, _ in self.calls]


class Harness:
    def __init__(self, db: Engine) -> None:
        self.db = db
        self.event_ids: set[UUID] = set()
        self.engine = create_async_engine(sqlalchemy_url(settings.database_url), poolclass=NullPool)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.mailer = FakeMailer()
        self.job = InvitationJob(self.sessions, self.mailer, LINK)

    def event(
        self, *attendees: UUID, invite_after: datetime = T0, promoter: UUID | None = None
    ) -> UUID:
        """An ended Event, due at `invite_after`, with a valid ticket for each of `attendees`."""
        event_id = uuid4()
        self.event_ids.add(event_id)
        self._write(
            ReviewableEvent(
                event_id=event_id,
                promoter_user_id=promoter,
                status=EventStatus.ENDED,
                changed_at=invite_after,
                invite_after=invite_after,
            )
        )
        for user_id in attendees:
            self.ticket(event_id, user_id)
        return event_id

    def ticket(self, event_id: UUID, user_id: UUID, status: TicketStatus = TicketStatus.VALID):
        self._write(
            TicketHolder(
                ticket_id=uuid4(), event_id=event_id, user_id=user_id, status=status, changed_at=T0
            )
        )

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
        """What WP3's consumer does on EventCancelled."""
        self.update_event(event_id, status=EventStatus.CANCELLED, invite_after=None)

    def run(self, now: datetime = T0, job: InvitationJob | None = None) -> RunReport:
        return asyncio.run((job or self.job).run_once(now=now, only=self.event_ids))

    def invitations(self, event_id: UUID) -> dict[UUID, tuple[Status, int]]:
        """Each invited user's (status, attempts)."""
        query = select(
            ReviewInvitation.user_id, ReviewInvitation.status, ReviewInvitation.attempts
        ).where(ReviewInvitation.event_id == event_id)
        with Session(self.db) as session:
            return {user: (status, attempts) for user, status, attempts in session.execute(query)}

    def sent_at(self, event_id: UUID, user_id: UUID) -> datetime | None:
        with Session(self.db) as session:
            invitation = session.get(ReviewInvitation, (event_id, user_id))
            assert invitation is not None
            return invitation.sent_at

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
            for column in (
                ReviewInvitation.event_id,
                Review.event_id,
                TicketHolder.event_id,
                ReviewableEvent.event_id,
            ):
                session.execute(delete(column.class_).where(column.in_(self.event_ids)))
            session.commit()


@pytest.fixture
def h(db: Engine) -> Iterator[Harness]:
    harness = Harness(db)
    yield harness
    harness.cleanup()


# ---------------------------------------------------------------- Who is invited, and when


def test_attendees_are_emailed_once_the_invite_time_comes(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(invitations, "INSERT_CHUNK", 1)  # one INSERT per attendee
    ana, rui = uuid4(), uuid4()
    event = h.event(ana, rui)

    early = h.run(T0 - timedelta(minutes=1))
    assert (early.events, h.mailer.calls) == (0, [])

    report = h.run(T0)

    assert (report.events, report.invited, report.outcomes[Outcome.SENT]) == (1, 2, 2)
    assert sorted(h.mailer.calls) == sorted(
        [(ana, event, review_link(LINK, event)), (rui, event, review_link(LINK, event))]
    )
    assert review_link(LINK, event) == f"https://front.test/events?event={event}"
    assert h.invitations(event) == {ana: (Status.SENT, 1), rui: (Status.SENT, 1)}
    assert h.sent_at(event, ana) is not None
    assert h.invites_done(event)


def test_each_attendee_is_emailed_once(h: Harness) -> None:
    ana = uuid4()
    event = h.event(ana)
    h.ticket(event, ana)  # a second ticket

    h.run(T0)
    again = h.run(LATER)  # the next run, and a run of another instance

    assert h.mailer.emailed() == [ana]
    assert (again.events, again.outcomes.total()) == (0, 0)


def test_only_holders_of_a_valid_ticket_are_invited(h: Harness) -> None:
    ana, rui = uuid4(), uuid4()
    event = h.event(ana)
    h.ticket(event, rui, TicketStatus.RETURNED)

    h.run(T0)

    assert h.mailer.emailed() == [ana]


def test_the_promoter_is_not_invited_to_review_their_own_event(h: Harness) -> None:
    ana, promoter = uuid4(), uuid4()
    event = h.event(ana, promoter, promoter=promoter)

    h.run(T0)

    assert h.invitations(event) == {ana: (Status.SENT, 1)}


def test_an_event_without_attendees_is_done(h: Harness) -> None:
    event = h.event()

    report = h.run(T0)

    assert (report.events, report.invited) == (1, 0)
    assert h.invites_done(event)


def test_a_cancelled_event_is_never_invited(h: Harness) -> None:
    event = h.event(uuid4())
    h.cancel(event)

    report = h.run(LATER)

    assert (report.events, h.mailer.calls) == (0, [])
    assert h.invitations(event) == {}


def test_an_event_found_more_than_7_days_late_is_done_without_emails(h: Harness) -> None:
    ana = uuid4()
    old, recent = h.event(uuid4()), h.event(ana, invite_after=T0 + timedelta(days=1))

    report = h.run(T0 + timedelta(days=7, minutes=1))  # say the job was off until now

    assert (report.too_old, report.events) == (1, 1)
    assert h.invitations(old) == {}
    assert h.invites_done(old)
    assert h.invitations(recent) == {ana: (Status.SENT, 1)}
    assert h.mailer.emailed() == [ana]


def test_an_event_found_within_7_days_is_invited(h: Harness) -> None:
    event = h.event(uuid4())

    report = h.run(T0 + timedelta(days=7))

    assert (report.too_old, report.events, report.outcomes[Outcome.SENT]) == (0, 1, 1)
    assert h.invites_done(event)


def test_the_limit_comes_from_the_job(h: Harness) -> None:
    event = h.event(uuid4())
    strict = InvitationJob(h.sessions, h.mailer, LINK, max_age=timedelta(hours=1))

    report = h.run(T0 + timedelta(hours=2), job=strict)

    assert report.too_old == 1
    assert h.invitations(event) == {}


# ---------------------------------------------------------------- Skipped


def test_an_attendee_who_reviewed_first_is_skipped(h: Harness) -> None:
    ana, rui = uuid4(), uuid4()
    event = h.event(ana, rui)
    h.review(ana, event)

    report = h.run(T0)

    assert h.mailer.emailed() == [rui]
    assert report.outcomes[Outcome.SKIPPED] == 1
    assert h.invitations(event)[ana] == (Status.SKIPPED, 0)


def test_an_event_cancelled_before_the_email_is_skipped(h: Harness) -> None:
    ana = uuid4()
    event = h.event(ana)
    h.mailer.failing.add(ana)
    h.run(T0)  # invited, but the email failed
    h.cancel(event)
    h.mailer.failing.clear()

    report = h.run(LATER)

    assert report.outcomes[Outcome.SKIPPED] == 1
    assert h.invitations(event) == {ana: (Status.SKIPPED, 1)}
    assert len(h.mailer.calls) == 1


def test_a_user_g4_no_longer_has_is_skipped(h: Harness) -> None:
    ana, gone = uuid4(), uuid4()
    event = h.event(ana, gone)
    h.mailer.unknown.add(gone)

    report = h.run(T0)

    assert report.outcomes == {Outcome.SENT: 1, Outcome.SKIPPED: 1}
    assert h.invitations(event) == {ana: (Status.SENT, 1), gone: (Status.SKIPPED, 1)}
    h.run(LATER)
    assert h.mailer.emailed().count(gone) == 1  # not tried again


def test_an_invitation_still_pending_after_7_days_is_skipped(h: Harness) -> None:
    ana = uuid4()
    event = h.event(ana)
    h.mailer.failing.add(ana)
    h.run(T0)  # the email failed, then the job was off for a week
    h.mailer.failing.clear()

    report = h.run(T0 + timedelta(days=8))

    assert report.outcomes == {Outcome.SKIPPED: 1}
    assert h.invitations(event) == {ana: (Status.SKIPPED, 1)}
    assert len(h.mailer.calls) == 1


# ---------------------------------------------------------------- Failures


def test_a_failed_email_is_tried_three_times_in_all(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    ana, rui = uuid4(), uuid4()
    event = h.event(ana, rui)
    h.mailer.failing.add(rui)

    first = h.run(T0)
    assert first.outcomes == {Outcome.SENT: 1, Outcome.RETRYING: 1}
    assert h.invitations(event)[rui] == (Status.PENDING, 1)

    assert h.run(LATER).outcomes == {Outcome.RETRYING: 1}
    with caplog.at_level(logging.ERROR, logger="review_service.invitations"):
        assert h.run(LATER).outcomes == {Outcome.GAVE_UP: 1}
    assert "Giving up on the review invitation" in caplog.text

    assert h.invitations(event)[rui] == (Status.SKIPPED, 3)
    h.run(LATER)
    assert h.mailer.emailed().count(rui) == 3  # never a fourth time


def test_a_failure_that_ends_tries_no_more(h: Harness) -> None:
    ana = uuid4()
    event = h.event(ana)
    h.mailer.failing.add(ana)
    h.run(T0)

    h.mailer.failing.clear()  # Mailtrap is back
    assert h.run(LATER).outcomes == {Outcome.SENT: 1}
    assert h.invitations(event) == {ana: (Status.SENT, 2)}


def test_a_bug_with_one_invitation_doesnt_stop_the_others(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    ana, rui = uuid4(), uuid4()
    event = h.event(ana, rui)
    h.mailer.broken.add(ana)

    with caplog.at_level(logging.ERROR, logger="review_service.invitations"):
        report = h.run(T0)

    assert report.outcomes == {Outcome.SENT: 1}
    assert h.invitations(event) == {ana: (Status.PENDING, 0), rui: (Status.SENT, 1)}
    assert "failed" in caplog.text


def test_two_runs_at_once_send_each_invitation_once(h: Harness) -> None:
    attendees = [uuid4() for _ in range(6)]
    event = h.event(*attendees)
    h.mailer.delay = 0.05  # so the two runs overlap
    other = InvitationJob(h.sessions, h.mailer, LINK)  # a second instance

    async def both() -> None:
        await asyncio.gather(
            h.job.run_once(now=T0, only=h.event_ids), other.run_once(now=T0, only=h.event_ids)
        )

    asyncio.run(both())

    assert sorted(h.mailer.emailed()) == sorted(attendees)
    assert set(h.invitations(event).values()) == {(Status.SENT, 1)}


# ---------------------------------------------------------------- Circuit breakers (#28)


def test_while_a_circuit_is_open_the_run_stops_without_using_attempts(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    ana, rui = uuid4(), uuid4()
    event = h.event(ana, rui)
    h.mailer.circuit_open = True

    with caplog.at_level(logging.WARNING):
        report = h.run(T0)

    assert (report.waiting, report.outcomes) == (2, {})
    assert h.invitations(event) == {ana: (Status.PENDING, 0), rui: (Status.PENDING, 0)}
    assert len(h.mailer.calls) == 1  # the run stopped at the first
    assert "stopped until the next run: G4 Users circuit is open. 2 invitation(s) wait" in (
        caplog.text
    )

    h.mailer.circuit_open = False
    assert h.run(LATER).outcomes == {Outcome.SENT: 2}
    assert h.invitations(event) == {ana: (Status.SENT, 1), rui: (Status.SENT, 1)}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_an_outage_of_g4_users_costs_three_attempts_then_none(h: Harness) -> None:
    """The job with the real clients and breakers; G4's Users service answers 503, then works."""
    users_up, users_requests, emails = False, [], []

    def g4(request: httpx.Request) -> httpx.Response:
        users_requests.append(request)
        if not users_up:
            return httpx.Response(503, json={"detail": "Service Unavailable"})
        user = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"user_id": user, "name": "Ana", "email": "a@b.org"})

    def mailtrap(request: httpx.Request) -> httpx.Response:
        emails.append(request)
        return httpx.Response(200, json={"success": True, "message_ids": ["m"]})

    clock = Clock()

    def breaker(name: str) -> CircuitBreaker:
        return CircuitBreaker(name, failure_threshold=3, open_for=60, clock=clock)

    notifications = Notifications(
        UsersClient(
            "https://users.test",
            "key",
            breaker=breaker("G4 Users"),
            transport=httpx.MockTransport(g4),
        ),
        MailtrapSender(
            "token",
            "reviews@dcn.test",
            breaker=breaker("Mailtrap"),
            transport=httpx.MockTransport(mailtrap),
        ),
    )
    job = InvitationJob(h.sessions, notifications, LINK)
    attendees = [uuid4() for _ in range(5)]
    event = h.event(*attendees)

    first = h.run(T0, job=job)  # 3 calls fail, the circuit opens, the run stops

    assert (first.outcomes, first.waiting) == ({Outcome.RETRYING: 3}, 2)
    assert sorted(attempts for _, attempts in h.invitations(event).values()) == [0, 0, 1, 1, 1]

    clock.now += 30
    second = h.run(LATER, job=job)  # still open: nobody is asked, no attempt is used

    assert (second.outcomes, second.waiting) == ({}, 5)
    assert len(users_requests) == 3
    assert sorted(attempts for _, attempts in h.invitations(event).values()) == [0, 0, 1, 1, 1]

    users_up = True
    clock.now += 30  # open_for has passed: the next call is the trial, and it works
    third = h.run(LATER + timedelta(minutes=10), job=job)

    assert (third.outcomes, third.waiting) == ({Outcome.SENT: 5}, 0)
    assert {status for status, _ in h.invitations(event).values()} == {Status.SENT}
    assert len(emails) == 5


# ---------------------------------------------------------------- Running it


def test_review_link() -> None:
    event = uuid4()

    assert review_link(LINK, event) == f"https://front.test/events?event={event}"
    assert review_link("https://front.test/app", event) == "https://front.test/app"
    assert review_link(None, event) is None
    assert review_link("", event) is None


def test_the_summary(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="review_service.invitations"):
        RunReport().log_summary()
        RunReport(
            events=1, invited=2, outcomes=Counter({Outcome.SENT: 1, Outcome.GAVE_UP: 1})
        ).log_summary()

    assert "nothing to do" in caplog.text
    assert "Events invited 1 (attendees 2), too old to invite 0; emails sent 1, skipped 0" in (
        caplog.text
    )
    assert "given up 1" in caplog.text


async def test_a_failed_run_is_followed_by_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    third = asyncio.Event()

    async def run_once(self: InvitationJob) -> RunReport:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("database down")
        if calls == 3:
            third.set()
        return RunReport()

    monkeypatch.setattr(InvitationJob, "run_once", run_once)
    job = InvitationJob(None, FakeMailer())  # type: ignore[arg-type]
    task = asyncio.create_task(job.run_forever(interval=0))
    await asyncio.wait_for(third.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.fixture
def email_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "invitations_enabled", True)
    monkeypatch.setattr(settings, "users_url", "https://users.test")
    monkeypatch.setattr(settings, "users_service_key", "key")
    monkeypatch.setattr(settings, "mailtrap_api_token", "token")
    monkeypatch.setattr(settings, "mail_from", "DCN Reviews <reviews@dcn.test>")
    monkeypatch.setattr(settings, "review_link", LINK)


async def test_starts_with_the_email_settings(
    email_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[float] = []

    async def run_forever(self: InvitationJob, interval: float) -> None:
        assert self.link == LINK
        assert self.max_age == timedelta(days=7)
        started.append(interval)

    monkeypatch.setattr(InvitationJob, "run_forever", run_forever)
    tasks = invitations.start()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)

    assert started == [600.0]
    assert [task.get_name() for task in tasks] == ["review-invitations"]


async def test_without_a_link_it_warns(
    email_settings: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def run_forever(self: InvitationJob, interval: float) -> None:
        pass

    monkeypatch.setattr(settings, "review_link", None)
    monkeypatch.setattr(InvitationJob, "run_forever", run_forever)
    with caplog.at_level(logging.WARNING, logger="review_service.invitations"):
        tasks = invitations.start()
    await asyncio.gather(*tasks)

    assert "REVIEW_LINK is not set" in caplog.text


def test_without_the_email_settings_it_doesnt_start(
    email_settings: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "mailtrap_api_token", None)
    monkeypatch.setattr(settings, "users_service_key", "")

    with caplog.at_level(logging.ERROR, logger="review_service.invitations"):
        assert invitations.start() == []

    assert "USERS_SERVICE_KEY, MAILTRAP_API_TOKEN not set" in caplog.text


def test_it_can_be_switched_off(email_settings: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "invitations_enabled", False)

    assert invitations.start() == []


# ---- The invite time's delay (INVITATIONS_DELAY_MIN) --------------------------------------------


def test_the_invite_delay_is_2_hours_unless_set() -> None:
    """An Event's invite time is 2 h after it ended (report §5.1), unless INVITATIONS_DELAY_MIN
    says otherwise, say 5 minutes for a demo in production; the consumer reads it at startup."""
    from review_service.consumer.handler import INVITE_DELAY

    assert Settings().invitations_delay_min == 120
    assert str(INVITE_DELAY) == "2:00:00"
    script = "from review_service.consumer.handler import INVITE_DELAY; print(INVITE_DELAY)"
    run = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "INVITATIONS_DELAY_MIN": "5"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert run.stdout.strip() == "0:05:00"


def test_the_invite_delay_cant_be_negative() -> None:
    with pytest.raises(ValidationError):
        Settings(invitations_delay_min=-1)
