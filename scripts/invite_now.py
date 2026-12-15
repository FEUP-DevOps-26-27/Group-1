"""Run the review invitation job now for one Event, as if its invite time had come (WP5, #29).

    uv run --env-file config/local.env python scripts/invite_now.py <eventId>

The job invites an Event's attendees INVITATIONS_DELAY_MIN after it ended (invite_after); this
runs it for that Event at once, as at its invite time (so the 7-day limit doesn't apply), then
prints each invitation. Run it again to retry the failed ones. Needs what the job needs: G4's Users
service and Mailtrap (MAILTRAP_API_TOKEN from the shell, see the README).
"""

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select

from review_service.clients.notifications import close_notifications, get_notifications
from review_service.config import settings
from review_service.db import SessionLocal, engine
from review_service.invitations import InvitationJob, missing_settings
from review_service.models import ReviewableEvent, ReviewInvitation


async def invite(event_id: UUID) -> int:
    try:
        async with SessionLocal() as session:
            event = await session.get(ReviewableEvent, event_id)
        if event is None:
            print(f"No Event {event_id}: G2's EventCompleted hasn't reached us.")
            return 1
        now = event.invite_after or datetime.now(UTC)  # as at its invite time
        job = InvitationJob(SessionLocal, get_notifications(), settings.review_link)
        report = await job.run_once(now=now, only=[event_id])
        report.log_summary()
        print(f"Event {event_id} ({event.status}): {report.invited} new invitation(s)")
        for outcome, count in sorted(report.outcomes.items()):
            print(f"  this run: {outcome} {count}")
        async with SessionLocal() as session:
            rows = await session.execute(
                select(ReviewInvitation)
                .where(ReviewInvitation.event_id == event_id)
                .order_by(ReviewInvitation.user_id)
            )
            for (invitation,) in rows:
                print(
                    f"  user {invitation.user_id}: {invitation.status}, "
                    f"{invitation.attempts} attempt(s)"
                )
        return 0
    finally:
        await close_notifications()
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("event", type=UUID, help="the Event's id")
    args = parser.parse_args()
    missing = missing_settings()
    if missing:
        sys.exit(f"{', '.join(missing)} not set: the invitations can't be emailed.")
    return asyncio.run(invite(args.event))


if __name__ == "__main__":
    sys.exit(main())
