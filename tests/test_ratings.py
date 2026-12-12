"""GET /api/v1/ratings/... (report §5.2.3): average, count and distribution, never 404."""

from datetime import datetime
from uuid import UUID, uuid4

from conftest import FakeTickets, Seed, assert_problem
from fastapi.testclient import TestClient

from review_service.clients.tickets import TicketsUnavailable
from review_service.models import Target

URL = "/api/v1/ratings"
NO_REVIEWS = {"1": 0, "2": 0, "3": 0, "4": 0, "5": 0}


def reviews(seed: Seed, target: Target, ratings: list[int], **ids: UUID) -> None:
    for rating in ratings:
        seed.review(
            uuid4(), ids.get("event_id", uuid4()), target, ids.get("venue_id"), rating=rating
        )


# ---------------------------------------------------------------- Events


def test_event_rating(client: TestClient, seed: Seed):
    event_id = uuid4()
    reviews(seed, Target.EVENT, [5, 4, 4], event_id=event_id)

    resp = client.get(f"{URL}/events/{event_id}")

    assert resp.status_code == 200, resp.text
    rating = resp.json()
    assert rating["eventId"] == str(event_id)
    assert rating["count"] == 3
    assert rating["average"] == 4.3
    assert rating["distribution"] == {"1": 0, "2": 0, "3": 0, "4": 2, "5": 1}
    assert datetime.fromisoformat(rating["stampedAt"])


def test_event_rating_ignores_venue_reviews_of_the_event(client: TestClient, seed: Seed):
    event_id = uuid4()
    reviews(seed, Target.EVENT, [2], event_id=event_id)
    reviews(seed, Target.VENUE, [5, 5], event_id=event_id, venue_id=uuid4())

    rating = client.get(f"{URL}/events/{event_id}").json()

    assert (rating["count"], rating["average"]) == (1, 2.0)


def test_event_without_reviews_has_count_zero(client: TestClient):
    rating = client.get(f"{URL}/events/{uuid4()}").json()

    assert (rating["count"], rating["average"]) == (0, None)
    assert rating["distribution"] == NO_REVIEWS


def test_average_rounds_half_up(client: TestClient, seed: Seed):
    event_id = uuid4()
    reviews(seed, Target.EVENT, [3, 4, 4, 4], event_id=event_id)  # 3.75

    assert client.get(f"{URL}/events/{event_id}").json()["average"] == 3.8


# ---------------------------------------------------------------- Venues


def test_venue_rating_spans_every_event_held_there(client: TestClient, seed: Seed):
    venue_id = uuid4()
    reviews(seed, Target.VENUE, [5], event_id=uuid4(), venue_id=venue_id)
    reviews(seed, Target.VENUE, [3], event_id=uuid4(), venue_id=venue_id)
    reviews(seed, Target.EVENT, [1], venue_id=venue_id)  # an Event review doesn't count

    rating = client.get(f"{URL}/venues/{venue_id}").json()

    assert rating["venueId"] == str(venue_id)
    assert (rating["count"], rating["average"]) == (2, 4.0)
    assert rating["distribution"] == {"1": 0, "2": 0, "3": 1, "4": 0, "5": 1}


def test_venue_without_reviews_has_count_zero(client: TestClient):
    rating = client.get(f"{URL}/venues/{uuid4()}").json()

    assert (rating["count"], rating["average"], rating["distribution"]) == (0, None, NO_REVIEWS)


def test_list_of_venue_ratings(client: TestClient, seed: Seed):
    rated, also_rated, only_event_reviews = uuid4(), uuid4(), uuid4()
    reviews(seed, Target.VENUE, [4, 5], venue_id=rated)
    reviews(seed, Target.VENUE, [1], venue_id=also_rated)
    reviews(seed, Target.EVENT, [5], venue_id=only_event_reviews)

    resp = client.get(f"{URL}/venues")

    assert resp.status_code == 200, resp.text
    listed = {entry["venueId"]: entry for entry in resp.json()}
    assert (listed[str(rated)]["average"], listed[str(rated)]["count"]) == (4.5, 2)
    assert (listed[str(also_rated)]["average"], listed[str(also_rated)]["count"]) == (1.0, 1)
    assert str(only_event_reviews) not in listed
    assert len({entry["stampedAt"] for entry in resp.json()}) == 1  # one stamp per answer
    assert set(listed[str(rated)]) == {"venueId", "average", "count", "stampedAt"}


def test_rating_with_invalid_id_is_400(client: TestClient):
    for path in (f"{URL}/events/abc", f"{URL}/venues/abc"):
        assert_problem(client.get(path), 400, "VALIDATION_ERROR")


# ---------------------------------------------------------------- Resilience (NFR1)


def test_reads_work_while_tickets_is_down(client: TestClient, seed: Seed, tickets: FakeTickets):
    tickets.result = TicketsUnavailable
    venue_id, event_id = uuid4(), uuid4()
    review_id = seed.review(uuid4(), event_id, Target.VENUE, venue_id)

    for path in (
        f"/api/v1/reviews/{review_id}",
        f"/api/v1/reviews?eventId={event_id}",
        f"{URL}/events/{event_id}",
        f"{URL}/venues/{venue_id}",
        f"{URL}/venues",
    ):
        assert client.get(path).status_code == 200, path
    assert tickets.calls == []
