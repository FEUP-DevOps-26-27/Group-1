"""GET /api/v1/reviews/{reviewId} and GET /api/v1/reviews (report §5.2.3)."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from conftest import Seed, assert_problem
from fastapi.testclient import TestClient

from review_service.models import Target

URL = "/api/v1/reviews"


def ids(resp) -> list[str]:
    assert resp.status_code == 200, resp.text
    return [review["reviewId"] for review in resp.json()]


# ---------------------------------------------------------------- GET /reviews/{reviewId}


def test_get_review(client: TestClient, seed: Seed):
    user_id, event_id, venue_id = uuid4(), uuid4(), uuid4()
    review_id = seed.review(user_id, event_id, Target.VENUE, venue_id, rating=4, content="Nice")

    resp = client.get(f"{URL}/{review_id}")

    assert resp.status_code == 200, resp.text
    review = resp.json()
    assert review == {
        "reviewId": str(review_id),
        "eventId": str(event_id),
        "target": "VENUE",
        "venueId": str(venue_id),
        "userId": str(user_id),
        "rating": 4,
        "content": "Nice",
        "createdAt": review["createdAt"],
        "updatedAt": None,
    }


def test_get_unknown_review_is_404(client: TestClient):
    assert_problem(client.get(f"{URL}/{uuid4()}"), 404, "REVIEW_NOT_FOUND")


def test_get_review_with_invalid_id_is_400(client: TestClient):
    assert_problem(client.get(f"{URL}/not-a-uuid"), 400, "VALIDATION_ERROR")


# ---------------------------------------------------------------- GET /reviews


def test_list_filters_by_event_newest_first(client: TestClient, seed: Seed):
    event_id, now = uuid4(), datetime.now(UTC)
    older = seed.review(uuid4(), event_id, Target.EVENT, created_at=now - timedelta(days=1))
    newer = seed.review(uuid4(), event_id, Target.EVENT, created_at=now)
    seed.review(uuid4(), uuid4(), Target.EVENT)  # another event

    assert ids(client.get(URL, params={"eventId": str(event_id)})) == [str(newer), str(older)]


def test_list_filters_by_user(client: TestClient, seed: Seed):
    user_id = uuid4()
    mine = {seed.review(user_id, uuid4(), Target.EVENT) for _ in range(2)}
    seed.review(uuid4(), uuid4(), Target.EVENT)

    assert set(ids(client.get(URL, params={"userId": str(user_id)}))) == {str(i) for i in mine}


def test_list_filters_by_venue(client: TestClient, seed: Seed):
    venue_id = uuid4()
    review_id = seed.review(uuid4(), uuid4(), Target.VENUE, venue_id)
    seed.review(uuid4(), uuid4(), Target.VENUE, uuid4())

    assert ids(client.get(URL, params={"venueId": str(venue_id)})) == [str(review_id)]


def test_list_combines_filters(client: TestClient, seed: Seed):
    event_id, venue_id = uuid4(), uuid4()
    event_review = seed.review(uuid4(), event_id, Target.EVENT)
    seed.review(uuid4(), event_id, Target.VENUE, venue_id)

    resp = client.get(URL, params={"eventId": str(event_id), "target": "EVENT"})

    assert ids(resp) == [str(event_review)]


def test_list_without_matches_is_empty(client: TestClient):
    assert ids(client.get(URL, params={"eventId": str(uuid4())})) == []


def test_list_rejects_invalid_filters(client: TestClient):
    for params in ({"eventId": "abc"}, {"target": "PROMOTER"}):
        assert_problem(client.get(URL, params=params), 400, "VALIDATION_ERROR")


def test_list_rejects_unknown_filters(client: TestClient):
    """A typo like `eventID` must not silently list every review."""
    resp = client.get(URL, params={"eventID": str(uuid4())})

    assert_problem(resp, 400, "VALIDATION_ERROR")
    assert "eventID" in resp.json()["detail"]


def test_detail_names_the_invalid_field(client: TestClient):
    resp = client.get(URL, params={"userId": "nope"})

    assert resp.json()["detail"].startswith("userId:")
