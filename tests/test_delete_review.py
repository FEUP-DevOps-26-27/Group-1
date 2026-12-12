"""DELETE /api/v1/reviews/{reviewId} (report §5.2.3, plan §6): author or ADMIN (FR8)."""

import logging
from uuid import UUID, uuid4

import pytest
from conftest import Seed, assert_problem, stored_reviews, user_headers
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from review_service.models import Target


def url(review_id: UUID) -> str:
    return f"/api/v1/reviews/{review_id}"


def test_author_can_delete(client: TestClient, db: Engine, seed: Seed):
    author, event_id = uuid4(), uuid4()
    review_id = seed.review(author, event_id, Target.EVENT)

    resp = client.delete(url(review_id), headers=user_headers(author))

    assert resp.status_code == 204
    assert resp.content == b""
    assert stored_reviews(db, event_id) == []


@pytest.mark.parametrize("roles", ["admin", "client,admin"])
def test_admin_can_delete_anyones_review(
    client: TestClient, db: Engine, seed: Seed, roles: str, caplog: pytest.LogCaptureFixture
):
    author, admin, event_id = uuid4(), uuid4(), uuid4()
    review_id = seed.review(author, event_id, Target.EVENT)

    with caplog.at_level(logging.INFO):
        resp = client.delete(url(review_id), headers=user_headers(admin, roles=roles))

    assert resp.status_code == 204
    assert stored_reviews(db, event_id) == []
    # FR8 moderation: who deleted which review, and on which event.
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert str(admin) in logged
    assert str(review_id) in logged
    assert str(event_id) in logged


def test_only_the_given_review_is_deleted(client: TestClient, db: Engine, seed: Seed):
    author, event_id = uuid4(), uuid4()
    event_review = seed.review(author, event_id, Target.EVENT)
    venue_review = seed.review(author, event_id, Target.VENUE, venue_id=uuid4())
    other_user_review = seed.review(uuid4(), event_id, Target.EVENT)

    resp = client.delete(url(event_review), headers=user_headers(author))

    assert resp.status_code == 204
    assert {r.review_id for r in stored_reviews(db, event_id)} == {venue_review, other_user_review}


def test_other_user_gets_403(client: TestClient, db: Engine, seed: Seed):
    event_id = uuid4()
    review_id = seed.review(uuid4(), event_id, Target.EVENT)

    resp = client.delete(url(review_id), headers=user_headers(uuid4()))

    assert_problem(resp, 403, "NOT_AUTHOR")
    assert len(stored_reviews(db, event_id)) == 1


def test_unknown_review_is_404(client: TestClient):
    resp = client.delete(url(uuid4()), headers=user_headers(uuid4()))

    assert_problem(resp, 404, "REVIEW_NOT_FOUND")


def test_admin_on_unknown_review_is_404(client: TestClient):
    resp = client.delete(url(uuid4()), headers=user_headers(uuid4(), roles="admin"))

    assert_problem(resp, 404, "REVIEW_NOT_FOUND")


def test_deleting_twice_is_404(client: TestClient, seed: Seed):
    author = uuid4()
    review_id = seed.review(author, uuid4(), Target.EVENT)

    first = client.delete(url(review_id), headers=user_headers(author))
    second = client.delete(url(review_id), headers=user_headers(author))

    assert first.status_code == 204
    assert_problem(second, 404, "REVIEW_NOT_FOUND")


def test_no_identity_is_401(client: TestClient, db: Engine, seed: Seed):
    event_id = uuid4()
    review_id = seed.review(uuid4(), event_id, Target.EVENT)

    resp = client.delete(url(review_id))

    assert_problem(resp, 401, "UNAUTHENTICATED")
    assert len(stored_reviews(db, event_id)) == 1


def test_service_name_only_is_401(client: TestClient, db: Engine, seed: Seed):
    event_id = uuid4()
    review_id = seed.review(uuid4(), event_id, Target.EVENT)

    resp = client.delete(url(review_id), headers={"X-Service-Name": "places"})

    assert_problem(resp, 401, "UNAUTHENTICATED")
    assert len(stored_reviews(db, event_id)) == 1


def test_invalid_review_id_is_rejected(client: TestClient):
    resp = client.delete("/api/v1/reviews/not-a-uuid", headers=user_headers(uuid4()))

    assert resp.status_code in (400, 422)
