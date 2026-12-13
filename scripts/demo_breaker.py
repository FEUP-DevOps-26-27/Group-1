"""Resilience demo (WP5): Tickets slows down, and the circuit breaker opens, then closes again.

    make local           # terminal 1: the API and its Docker services
    make demo-breaker    # terminal 2

It adds an ended Event to the LOCAL database and slows the fake Tickets down past the API's
deadline (TICKETS_TIMEOUT_S, 2 s). Then it creates reviews, each from a new user, and shows how
long each answer took and whether the request reached Tickets:

* the first CIRCUIT_FAILURE_THRESHOLD (5) wait for the deadline, reach Tickets and answer 503
  TICKETS_UNAVAILABLE;
* then the circuit is open: 503 at once, and Tickets gets no more requests, even once it is fast
  again;
* after CIRCUIT_RESET_S (30 s) one trial call goes through. Tickets answers, so the review is
  created (201) and the circuit is closed.

Tickets is made fast again at the end, whatever happens. The API's log shows the circuit opening
and closing. Give the API and the demo the same settings, e.g. `CIRCUIT_RESET_S=10` for both.
"""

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
from review_service.models import EventStatus, ReviewableEvent

API = "http://127.0.0.1:8000"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
SLOWER_THAN_DEADLINE_S = 3  # how much longer than the API waits the fake Tickets takes


def seed() -> str:
    """An ended Event, with no reviews yet. Returns its eventId."""
    event_id, now = uuid4(), datetime.now(UTC)
    engine = create_engine(sqlalchemy_url(settings.database_url))
    with Session(engine) as session, session.begin():
        session.add(
            ReviewableEvent(
                event_id=event_id, venue_id=uuid4(), status=EventStatus.ENDED, changed_at=now
            )
        )
    engine.dispose()
    return str(event_id)


class FakeTickets:
    """The fake Tickets' WireMock admin API: its settings, and the requests it received."""

    def __init__(self, url: str) -> None:
        self._admin = httpx.Client(base_url=f"{url}/__admin", timeout=5)

    def settings(self) -> dict:
        response = self._admin.get("/settings")
        response.raise_for_status()
        return response.json()["settings"]

    def replace_settings(self, new: dict) -> None:
        """WireMock replaces all of its settings with `new`."""
        self._admin.post("/settings", json=new).raise_for_status()

    def requests(self) -> int:
        """Requests received at the endpoint we call, counted on arrival."""
        response = self._admin.post(
            "/requests/count", json={"method": "GET", "urlPath": "/api/v1/tickets"}
        )
        response.raise_for_status()
        return response.json()["count"]


def create_review(api: httpx.Client, tickets: FakeTickets, event_id: str) -> None:
    """POST /api/v1/reviews from a new user; print the answer, its time and if Tickets was asked."""
    headers = {"Authorization": f"Bearer {mint(uuid4())}"}  # a logged-in client, as from G4
    before = tickets.requests()
    started = time.monotonic()
    resp = api.post(
        "/api/v1/reviews",
        json={"eventId": event_id, "target": "EVENT", "rating": 4},
        headers=headers,
    )
    took = time.monotonic() - started
    code = resp.json().get("code", "") if resp.status_code >= 400 else ""
    reached = "reached Tickets" if tickets.requests() > before else "Tickets not called"
    print(f"  {resp.status_code} {code:<20} {took:5.2f} s   {reached}")


def countdown(seconds: float) -> None:
    for left in range(round(seconds), 0, -1):
        print(f"\r  waiting {left:>3} s ", end="", flush=True)
        time.sleep(1)
    print("\r" + " " * 20 + "\r", end="")


def main() -> None:
    host = urlsplit(settings.database_url).hostname
    if host not in LOCAL_HOSTS:
        sys.exit(f"Refusing to seed demo data into {host}: run it with ENV=local.")
    if not settings.tickets_url:
        sys.exit("TICKETS_URL is not set: run it with ENV=local.")
    try:
        httpx.get(f"{API}/health", timeout=5)
    except httpx.TransportError:
        sys.exit(f"The API isn't answering on {API}: start it first with `make local`.")

    threshold, reset_s = settings.circuit_failure_threshold, settings.circuit_reset_s
    deadline_s = settings.tickets_timeout_s
    delay_s = deadline_s + SLOWER_THAN_DEADLINE_S
    event_id = seed()
    tickets = FakeTickets(settings.tickets_url)
    saved = tickets.settings()

    with httpx.Client(base_url=API, timeout=delay_s + 10) as api:
        try:
            tickets.replace_settings({**saved, "fixedDelay": int(delay_s * 1000)})
            print(
                f"\nThe fake Tickets now answers in {delay_s:g} s; the API waits {deadline_s:g} s."
            )
            print(f"Creating reviews (the circuit opens after {threshold} failures in a row):")
            for _ in range(threshold + 2):
                create_review(api, tickets, event_id)
        finally:
            tickets.replace_settings(saved)

        print(f"\nThe fake Tickets is fast again, but the circuit stays open for {reset_s:g} s:")
        create_review(api, tickets, event_id)
        countdown(reset_s)
        print("Then one trial call goes through. Tickets answers, so the circuit closes:")
        create_review(api, tickets, event_id)
        create_review(api, tickets, event_id)


if __name__ == "__main__":
    main()
