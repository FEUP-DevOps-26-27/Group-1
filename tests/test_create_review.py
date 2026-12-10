"""POST /api/v1/reviews (report §5.2.3). Plan: WP1_POST_TESTS.md, sections A–G."""

from uuid import uuid4

import pytest
from conftest import FakeTickets, Seed, assert_problem, body, stored_reviews, user_headers
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from review_service.clients.tickets import TicketsUnavailable
from review_service.models import Target

URL = "/api/v1/reviews"


# ---------------------------------------------------------------- A. Happy path


def test_create_event_review(client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets):
    event_id, _ = seed.ended_event()
    user_id = uuid4()

    resp = client.post(
        URL, json=body(event_id, rating=5, content="Loved it"), headers=user_headers(user_id)
    )

    assert resp.status_code == 201, resp.text
    review = resp.json()
    assert resp.headers["location"] == f"{URL}/{review['reviewId']}"
    assert review["eventId"] == str(event_id)
    assert review["target"] == "EVENT"
    assert review["venueId"] is None
    assert review["userId"] == str(user_id)
    assert review["rating"] == 5
    assert review["content"] == "Loved it"
    assert review["createdAt"]
    assert review["updatedAt"] is None
    [row] = stored_reviews(db, event_id)
    assert str(row.review_id) == review["reviewId"]
    assert row.user_id == user_id


def test_create_venue_review_takes_venue_from_projection(
    client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets
):
    event_id, venue_id = seed.ended_event()

    resp = client.post(URL, json=body(event_id, Target.VENUE), headers=user_headers(uuid4()))

    assert resp.status_code == 201, resp.text
    assert resp.json()["target"] == "VENUE"
    assert resp.json()["venueId"] == str(venue_id)
    [row] = stored_reviews(db, event_id)
    assert row.venue_id == venue_id


def test_event_and_venue_reviews_of_same_event_both_allowed(
    client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets
):
    event_id, _ = seed.ended_event()
    headers = user_headers(uuid4())

    first = client.post(URL, json=body(event_id, Target.EVENT), headers=headers)
    second = client.post(URL, json=body(event_id, Target.VENUE), headers=headers)

    assert (first.status_code, second.status_code) == (201, 201)
    assert {r.target for r in stored_reviews(db, event_id)} == {Target.EVENT, Target.VENUE}


def test_content_is_optional(client: TestClient, seed: Seed, tickets: FakeTickets):
    event_id, _ = seed.ended_event()

    resp = client.post(URL, json=body(event_id, content=None), headers=user_headers(uuid4()))

    assert resp.status_code == 201, resp.text
    assert resp.json()["content"] is None


def test_tickets_called_with_event_and_user(client: TestClient, seed: Seed, tickets: FakeTickets):
    event_id, _ = seed.ended_event()
    user_id = uuid4()

    client.post(URL, json=body(event_id), headers=user_headers(user_id))

    assert tickets.calls == [(event_id, user_id)]


# ---------------------------------------------------------------- B. Security


def test_no_identity_is_401(client: TestClient, seed: Seed, tickets: FakeTickets):
    event_id, _ = seed.ended_event()

    resp = client.post(URL, json=body(event_id))

    assert_problem(resp, 401, "UNAUTHENTICATED")
    assert tickets.calls == []


def test_service_name_only_is_401(client: TestClient, seed: Seed, tickets: FakeTickets):
    """§6: `X-Service-Name` proves nothing, and service calls are read-only."""
    event_id, _ = seed.ended_event()

    resp = client.post(URL, json=body(event_id), headers={"X-Service-Name": "places"})

    assert_problem(resp, 401, "UNAUTHENTICATED")
    assert tickets.calls == []


def test_invalid_user_id_header_is_401(client: TestClient, seed: Seed, tickets: FakeTickets):
    event_id, _ = seed.ended_event()

    resp = client.post(
        URL, json=body(event_id), headers={"X-User-Id": "not-a-uuid", "X-User-Roles": "USER"}
    )

    assert_problem(resp, 401, "UNAUTHENTICATED")
    assert tickets.calls == []


def test_user_id_in_body_is_ignored(
    client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets
):
    """§6: userId comes from the authenticated identity, never from the body."""
    event_id, _ = seed.ended_event()
    caller, other = uuid4(), uuid4()

    resp = client.post(
        URL, json={**body(event_id), "userId": str(other)}, headers=user_headers(caller)
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["userId"] == str(caller)
    [row] = stored_reviews(db, event_id)
    assert row.user_id == caller
    assert tickets.calls == [(event_id, caller)]


def test_venue_id_in_body_is_ignored(
    client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets
):
    """§6: venueId is copied from the projection, never sent by the client."""
    event_id, venue_id = seed.ended_event()

    resp = client.post(
        URL,
        json={**body(event_id, Target.VENUE), "venueId": str(uuid4())},
        headers=user_headers(uuid4()),
    )

    assert resp.status_code == 201, resp.text
    assert resp.json()["venueId"] == str(venue_id)
    [row] = stored_reviews(db, event_id)
    assert row.venue_id == venue_id


# ---------------------------------------------------------------- C. Event state


def test_unknown_event_is_422_not_ended(client: TestClient, tickets: FakeTickets):
    resp = client.post(URL, json=body(uuid4()), headers=user_headers(uuid4()))

    assert_problem(resp, 422, "EVENT_NOT_ENDED")
    assert tickets.calls == []


def test_cancelled_event_is_422_cancelled(
    client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets
):
    event_id = seed.cancelled_event()

    resp = client.post(URL, json=body(event_id), headers=user_headers(uuid4()))

    assert_problem(resp, 422, "EVENT_CANCELLED")
    assert tickets.calls == []
    assert stored_reviews(db, event_id) == []


def test_venue_review_without_venue_is_422(client: TestClient, seed: Seed, tickets: FakeTickets):
    """Our own defensive rule (not in the report); drop it if the team decides otherwise."""
    event_id = seed.ended_event_without_venue()

    resp = client.post(URL, json=body(event_id, Target.VENUE), headers=user_headers(uuid4()))

    assert_problem(resp, 422, "EVENT_NOT_ENDED")
    assert tickets.calls == []


# ---------------------------------------------------------------- D. Duplicates


@pytest.mark.parametrize("target", [Target.EVENT, Target.VENUE])
def test_duplicate_review_is_409(
    client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets, target: Target
):
    event_id, venue_id = seed.ended_event()
    user_id = uuid4()
    seed.review(user_id, event_id, target, venue_id if target is Target.VENUE else None)

    resp = client.post(URL, json=body(event_id, target), headers=user_headers(user_id))

    assert_problem(resp, 409, "ALREADY_REVIEWED")
    assert tickets.calls == []
    assert len(stored_reviews(db, event_id)) == 1


def test_concurrent_duplicate_is_409(
    client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets
):
    """A parallel POST wins the race between our duplicate check and our insert, so the unique
    constraint fires. That must be a 409, not a 500."""
    event_id, _ = seed.ended_event()
    user_id = uuid4()
    tickets.on_call = lambda *_: seed.review(user_id, event_id, Target.EVENT)

    resp = client.post(URL, json=body(event_id), headers=user_headers(user_id))

    assert_problem(resp, 409, "ALREADY_REVIEWED")
    assert len(stored_reviews(db, event_id)) == 1


# ---------------------------------------------------------------- E. Attendance


def test_non_attendee_is_403(client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets):
    event_id, _ = seed.ended_event()
    tickets.result = False

    resp = client.post(URL, json=body(event_id), headers=user_headers(uuid4()))

    assert_problem(resp, 403, "NOT_ATTENDEE")
    assert stored_reviews(db, event_id) == []


def test_tickets_down_is_503(client: TestClient, db: Engine, seed: Seed, tickets: FakeTickets):
    event_id, _ = seed.ended_event()
    tickets.result = TicketsUnavailable

    resp = client.post(URL, json=body(event_id), headers=user_headers(uuid4()))

    assert_problem(resp, 503, "TICKETS_UNAVAILABLE")
    assert stored_reviews(db, event_id) == []


# ---------------------------------------------------------------- F. Check order


def test_order_event_not_ended_beats_not_attendee(client: TestClient, tickets: FakeTickets):
    tickets.result = False

    resp = client.post(URL, json=body(uuid4()), headers=user_headers(uuid4()))

    assert_problem(resp, 422, "EVENT_NOT_ENDED")
    assert tickets.calls == []


def test_order_cancelled_beats_already_reviewed(
    client: TestClient, seed: Seed, tickets: FakeTickets
):
    event_id = seed.cancelled_event()
    user_id = uuid4()
    seed.review(user_id, event_id, Target.EVENT)

    resp = client.post(URL, json=body(event_id), headers=user_headers(user_id))

    assert_problem(resp, 422, "EVENT_CANCELLED")


def test_order_already_reviewed_beats_tickets_down(
    client: TestClient, seed: Seed, tickets: FakeTickets
):
    event_id, _ = seed.ended_event()
    user_id = uuid4()
    seed.review(user_id, event_id, Target.EVENT)
    tickets.result = TicketsUnavailable

    resp = client.post(URL, json=body(event_id), headers=user_headers(user_id))

    assert_problem(resp, 409, "ALREADY_REVIEWED")
    assert tickets.calls == []


def test_order_invalid_body_beats_event_not_ended(client: TestClient, tickets: FakeTickets):
    """Validation comes first: 400 once WP2 lands, FastAPI's 422 until then."""
    resp = client.post(URL, json=body(uuid4(), rating=0), headers=user_headers(uuid4()))

    assert resp.status_code in (400, 422)
    assert resp.json().get("code") != "EVENT_NOT_ENDED"
    assert tickets.calls == []


# ---------------------------------------------------------------- G. Validation

MISSING = object()


@pytest.mark.xfail(reason="400 needs WP2's validation handler", strict=True)
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rating", 0),
        ("rating", 6),
        ("rating", "4"),
        ("target", "FOO"),
        ("eventId", "abc"),
        ("content", "x" * 2001),
        ("eventId", MISSING),
        ("rating", MISSING),
    ],
    ids=lambda v: "missing" if v is MISSING else str(v)[:12],
)
def test_invalid_body_is_400(
    client: TestClient, seed: Seed, tickets: FakeTickets, field: str, value: object
):
    event_id, _ = seed.ended_event()
    payload = body(event_id)
    if value is MISSING:
        del payload[field]
    else:
        payload[field] = value

    resp = client.post(URL, json=payload, headers=user_headers(uuid4()))

    assert_problem(resp, 400, "VALIDATION_ERROR")
    assert tickets.calls == []
