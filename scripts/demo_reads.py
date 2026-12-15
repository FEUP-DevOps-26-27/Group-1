"""Resilience demo: reads keep working while Tickets (G3) is down.

    make local         # terminal 1: the API and its Docker services
    make demo-reads    # terminal 2 (with the API container, `make stack`: docker=1)

It adds an ended Event with one review to the LOCAL database, stops the fake Tickets container and
calls the API. Every read answers 200; only creating a review, the one call that needs Tickets,
answers 503 TICKETS_UNAVAILABLE. Tickets is started again at the end.
"""

import subprocess
import sys
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from dev_token import mint
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from review_service.config import settings, sqlalchemy_url
from review_service.models import EventStatus, Review, ReviewableEvent, Target

API = "http://127.0.0.1:8000"
GATEWAY = "http://127.0.0.1:8080"  # the Gateway stand-in, which passes /tickets/* to the fake G3
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def seed() -> tuple[str, str, str]:
    """An ended Event with one Venue review. Returns (eventId, venueId, reviewId)."""
    event_id, venue_id, review_id, now = uuid4(), uuid4(), uuid4(), datetime.now(UTC)
    engine = create_engine(sqlalchemy_url(settings.database_url))
    with Session(engine) as session, session.begin():
        session.add(
            ReviewableEvent(
                event_id=event_id, venue_id=venue_id, status=EventStatus.ENDED, changed_at=now
            )
        )
        session.flush()
        session.add(
            Review(
                review_id=review_id,
                user_id=uuid4(),
                event_id=event_id,
                target=Target.VENUE,
                venue_id=venue_id,
                rating=5,
                content="Great sound, and easy to get to by metro.",
                created_at=now,
            )
        )
    engine.dispose()
    return str(event_id), str(venue_id), str(review_id)


def tickets(action: str) -> None:
    subprocess.run(["docker", "compose", action, "tickets"], check=True, capture_output=True)
    print(f"\n$ docker compose {action} tickets")


def wait_for_tickets(event_id: str, user: dict, seconds: int = 30) -> None:
    """Until G3 answers through the Gateway, as the API asks it: `docker compose start` returns
    before WireMock answers, and the Gateway may take a moment longer to reach it again."""
    for _ in range(seconds):
        try:
            url = f"{GATEWAY}/tickets/me?eventId={event_id}"
            if httpx.get(url, headers=user, timeout=1).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(1)
    sys.exit("Tickets did not come back")


def call(client: httpx.Client, method: str, path: str, **kwargs) -> None:
    resp = client.request(method, path, **kwargs)
    code = resp.json().get("code", "") if resp.status_code >= 400 else ""
    print(f"  {resp.status_code} {code:<20} {method} {path}")


def main() -> None:
    host = urlsplit(settings.database_url).hostname
    if host not in LOCAL_HOSTS:
        sys.exit(f"Refusing to seed demo data into {host}: run it with ENV=local.")

    event_id, venue_id, review_id = seed()
    user = {"Authorization": f"Bearer {mint(uuid4())}"}  # a logged-in client, as from G4
    new_review = {
        "eventId": event_id,
        "target": "EVENT",
        "rating": 4,
        "content": "A great night, though the opening act started half an hour late.",
    }

    with httpx.Client(base_url=API, timeout=10) as client:
        try:
            tickets("stop")
            print("Reads, served from our own database:")
            call(client, "GET", f"/api/v1/reviews/{review_id}")
            call(client, "GET", f"/api/v1/reviews?eventId={event_id}")
            call(client, "GET", f"/api/v1/ratings/events/{event_id}")
            call(client, "GET", f"/api/v1/ratings/venues/{venue_id}")
            call(client, "GET", "/api/v1/ratings/venues")
            print("Creating a review needs Tickets to check attendance:")
            call(client, "POST", "/api/v1/reviews", json=new_review, headers=user)
        finally:
            tickets("start")

        wait_for_tickets(event_id, user)
        print("Tickets is back:")
        call(client, "POST", "/api/v1/reviews", json=new_review, headers=user)


if __name__ == "__main__":
    main()
