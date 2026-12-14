"""Send one review invitation email now (WP5, #27): G4's Users service, then Mailtrap.

    uv run --env-file config/local.env python scripts/send_invitation.py <userId>
    uv run --env-file config/local.env python scripts/send_invitation.py <userId> <eventId> <link>

Needs MAILTRAP_API_TOKEN (and MAILTRAP_SANDBOX_ID to catch the email in our Mailtrap Sandbox) in
the environment. With G4's local platform running instead of our G4 Users stand-in, pass a userId
registered there to email that user. Until the invitation job (#29) sends them, this is the way to
send one by hand.
"""

import argparse
import asyncio
import sys
from uuid import UUID, uuid4

from review_service.clients.notifications import (
    NoSuchUser,
    NotificationsUnavailable,
    close_notifications,
    get_notifications,
)


async def send(user_id: UUID, event_id: UUID, link: str | None) -> int:
    try:
        await get_notifications().send_review_invitation(user_id, event_id, link)
    except NoSuchUser:
        print(f"G4 has no user {user_id}: nobody to invite", file=sys.stderr)
        return 1
    except NotificationsUnavailable as exc:
        print(f"Not sent: {exc}", file=sys.stderr)
        return 1
    finally:
        await close_notifications()
    print(f"Sent the review invitation for Event {event_id} to user {user_id}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("user_id", type=UUID, help="G4's userId of the attendee")
    parser.add_argument("event_id", type=UUID, nargs="?", default=None, help="default: a new one")
    parser.add_argument("link", nargs="?", default=None, help="the review link in the email")
    args = parser.parse_args()
    return asyncio.run(send(args.user_id, args.event_id or uuid4(), args.link))


if __name__ == "__main__":
    sys.exit(main())
