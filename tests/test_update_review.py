"""PATCH /api/v1/reviews/{reviewId} (report §5.2.3, plan §5): author only."""

from uuid import UUID, uuid4

import pytest
from conftest import Seed, assert_problem, stored_reviews, user_headers
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from review_service.models import Target


def url(review_id: UUID) -> str:
    return f"/api/v1/reviews/{review_id}"


def make_review(seed: Seed, author: UUID, rating: int = 3, content: str | None = "Nice"):
    event_id = uuid4()
    review_id = seed.review(author, event_id, Target.EVENT, rating=rating, content=content)
    return event_id, review_id


# ---------------------------------------------------------------- success


def test_author_can_edit_rating_and_content(client: TestClient, db: Engine, seed: Seed):
    author = uuid4()
    event_id, review_id = make_review(seed, author)

    resp = client.patch(
        url(review_id), json={"rating": 5, "content": "Even better"}, headers=user_headers(author)
    )

    assert resp.status_code == 200, resp.text
    review = resp.json()
    assert (review["rating"], review["content"]) == (5, "Even better")
    assert review["reviewId"] == str(review_id)
    assert review["eventId"] == str(event_id)
    assert review["userId"] == str(author)
    assert review["updatedAt"] is not None
    [row] = stored_reviews(db, event_id)
    assert (row.rating, row.content) == (5, "Even better")
    assert row.updated_at is not None


def test_rating_only_keeps_content(client: TestClient, db: Engine, seed: Seed):
    author = uuid4()
    event_id, review_id = make_review(seed, author, content="Keep me")

    resp = client.patch(url(review_id), json={"rating": 1}, headers=user_headers(author))

    assert resp.status_code == 200, resp.text
    assert (resp.json()["rating"], resp.json()["content"]) == (1, "Keep me")
    [row] = stored_reviews(db, event_id)
    assert (row.rating, row.content) == (1, "Keep me")


def test_content_only_keeps_rating(client: TestClient, db: Engine, seed: Seed):
    author = uuid4()
    event_id, review_id = make_review(seed, author, rating=4)

    resp = client.patch(url(review_id), json={"content": "Changed"}, headers=user_headers(author))

    assert resp.status_code == 200, resp.text
    [row] = stored_reviews(db, event_id)
    assert (row.rating, row.content) == (4, "Changed")


def test_null_content_removes_the_comment(client: TestClient, db: Engine, seed: Seed):
    author = uuid4()
    event_id, review_id = make_review(seed, author, content="Remove me")

    resp = client.patch(url(review_id), json={"content": None}, headers=user_headers(author))

    assert resp.status_code == 200, resp.text
    assert resp.json()["content"] is None
    [row] = stored_reviews(db, event_id)
    assert row.content is None
    assert row.rating == 3


# ---------------------------------------------------------------- 400: nothing valid to change


@pytest.mark.parametrize("payload", [{}, {"rating": None}, {"rating": None, "content": "x"}])
def test_empty_body_or_null_rating_is_400(
    client: TestClient, db: Engine, seed: Seed, payload: dict
):
    author = uuid4()
    event_id, review_id = make_review(seed, author)

    resp = client.patch(url(review_id), json=payload, headers=user_headers(author))

    assert_problem(resp, 400, "VALIDATION_ERROR")
    [row] = stored_reviews(db, event_id)
    assert (row.rating, row.content, row.updated_at) == (3, "Nice", None)


@pytest.mark.parametrize(
    "payload",
    [
        {"eventId": str(uuid4())},
        {"target": "VENUE"},
        {"rating": 5, "eventId": str(uuid4())},
        {"rating": 5, "userId": str(uuid4())},
        {"rating": 5, "foo": "bar"},
    ],
    ids=["eventId", "target", "rating+eventId", "rating+userId", "unknown"],
)
def test_immutable_or_unknown_fields_are_rejected(
    client: TestClient, db: Engine, seed: Seed, payload: dict
):
    """400 once WP2's validation handler lands; FastAPI's 422 until then."""
    author = uuid4()
    event_id, review_id = make_review(seed, author)

    resp = client.patch(url(review_id), json=payload, headers=user_headers(author))

    assert resp.status_code in (400, 422)
    [row] = stored_reviews(db, event_id)
    assert (row.rating, row.updated_at, row.target) == (3, None, Target.EVENT)


@pytest.mark.parametrize("rating", [0, 6, "4", True, 4.5])
def test_invalid_rating_is_rejected(client: TestClient, db: Engine, seed: Seed, rating):
    author = uuid4()
    event_id, review_id = make_review(seed, author)

    resp = client.patch(url(review_id), json={"rating": rating}, headers=user_headers(author))

    assert resp.status_code in (400, 422)
    assert stored_reviews(db, event_id)[0].rating == 3


# ---------------------------------------------------------------- 401 / 403 / 404


def test_no_identity_is_401(client: TestClient, seed: Seed):
    _, review_id = make_review(seed, uuid4())

    resp = client.patch(url(review_id), json={"rating": 5})

    assert_problem(resp, 401, "UNAUTHENTICATED")


def test_service_name_only_is_401(client: TestClient, seed: Seed):
    _, review_id = make_review(seed, uuid4())

    resp = client.patch(url(review_id), json={"rating": 5}, headers={"X-Service-Name": "places"})

    assert_problem(resp, 401, "UNAUTHENTICATED")


@pytest.mark.parametrize("roles", ["client", "admin", "client,admin"])
def test_only_the_author_can_edit(client: TestClient, db: Engine, seed: Seed, roles: str):
    """§3 and §5.2.3: ADMIN can delete but not edit."""
    event_id, review_id = make_review(seed, uuid4())

    resp = client.patch(
        url(review_id), json={"rating": 5}, headers=user_headers(uuid4(), roles=roles)
    )

    assert_problem(resp, 403, "NOT_AUTHOR")
    [row] = stored_reviews(db, event_id)
    assert (row.rating, row.updated_at) == (3, None)


def test_unknown_review_is_404(client: TestClient):
    resp = client.patch(url(uuid4()), json={"rating": 5}, headers=user_headers(uuid4()))

    assert_problem(resp, 404, "REVIEW_NOT_FOUND")


def test_invalid_review_id_is_rejected(client: TestClient):
    resp = client.patch(
        "/api/v1/reviews/not-a-uuid", json={"rating": 5}, headers=user_headers(uuid4())
    )

    assert resp.status_code in (400, 422)


def test_empty_body_beats_not_found(client: TestClient):
    """Check order: the body is validated before anything is looked up."""
    resp = client.patch(url(uuid4()), json={}, headers=user_headers(uuid4()))

    assert_problem(resp, 400, "VALIDATION_ERROR")
