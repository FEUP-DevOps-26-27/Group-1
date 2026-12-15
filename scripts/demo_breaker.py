"""Show the circuit breakers on G4's Users service and Mailtrap at work (WP5, #28).

    uv run --env-file config/local.env python scripts/demo_breaker.py <eventId> [--every 15]

Runs the review invitation job for one ended Event every --every seconds, as at the Event's invite
time, with the clients and circuit breakers the API uses (CIRCUIT_FAILURE_THRESHOLD,
CIRCUIT_OPEN_S), and prints after each run what happened, the two circuits' states and the
invitations' statuses and attempts. Stop G4's Users service before starting it, start the service
again while it runs, and see the circuit open, stay open without using attempts, then close. It
ends once no invitation is PENDING, or with Ctrl+C. The README's "Circuit breakers (WP5)" has
the whole demo.
"""

import argparse
import asyncio
import logging
import sys
from collections import Counter
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select

from review_service.clients.notifications import close_notifications, get_notifications
from review_service.config import settings
from review_service.db import SessionLocal, engine
from review_service.invitations import InvitationJob, missing_settings
from review_service.models import InvitationStatus, ReviewableEvent, ReviewInvitation


async def invitations(event_id: UUID) -> Counter[tuple[str, int]]:
    """How many of the Event's invitations have each (status, attempts)."""
    async with SessionLocal() as session:
        rows = await session.execute(
            select(ReviewInvitation.status, ReviewInvitation.attempts).where(
                ReviewInvitation.event_id == event_id
            )
        )
        return Counter((str(status), attempts) for status, attempts in rows)


async def demo(event_id: UUID, every: float) -> int:
    try:
        async with SessionLocal() as session:
            event = await session.get(ReviewableEvent, event_id)
        if event is None:
            print(f"No Event {event_id}: G2's EventCompleted hasn't reached us.")
            return 1
        now = event.invite_after or datetime.now(UTC)  # as at its invite time
        notifications = get_notifications()
        job = InvitationJob(SessionLocal, notifications, settings.review_link)
        breakers = (notifications.users.breaker, notifications.email.breaker)
        print(
            f"Circuit breakers: open after {settings.circuit_failure_threshold} failures in a "
            f"row, for {settings.circuit_open_s:g} s. A run every {every:g} s; Ctrl+C to stop.\n"
        )
        run = 0
        while True:
            run += 1
            report = await job.run_once(now=now, only=[event_id])
            done = ", ".join(f"{o} {n}" for o, n in sorted(report.outcomes.items()))
            states = ", ".join(f"{b.name} {b.state}" for b in breakers)
            counts = await invitations(event_id)
            print(
                f"{datetime.now():%H:%M:%S} run {run}: {done or 'nobody emailed'}; "
                f"waiting for the next run {report.waiting} | circuits: {states}"
            )
            for (status, attempts), count in sorted(counts.items()):
                print(f"    {count} invitation(s) {status}, {attempts} attempt(s)")
            if counts and not any(s == InvitationStatus.PENDING for s, _ in counts):
                print("No invitation is PENDING any more.")
                return 0
            await asyncio.sleep(every)
    finally:
        await close_notifications()
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("event", type=UUID, help="the Event's id")
    parser.add_argument("--every", type=float, default=15.0, help="seconds between runs")
    args = parser.parse_args()
    missing = missing_settings()
    if missing:
        sys.exit(f"{', '.join(missing)} not set: the invitations can't be emailed.")
    # The job's and the breakers' log lines, between the runs.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        return asyncio.run(demo(args.event, args.every))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
