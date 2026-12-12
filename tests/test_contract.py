"""The running service answers what `openapi.json` documents (rubric: OpenAPI).

Every call checks that its status code is documented for that path and method, and that its body
matches the documented schema. Between them the calls cover every endpoint and status we return.
"""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from conftest import FakeTickets, Seed, body, user_headers
from fastapi.testclient import TestClient
from httpx import Response
from jsonschema import Draft202012Validator

from review_service.clients.tickets import TicketsUnavailable
from review_service.models import Target

SPEC = json.loads((Path(__file__).parents[1] / "openapi.json").read_text())

REVIEWS = "/api/v1/reviews"
REVIEW = "/api/v1/reviews/{reviewId}"
EVENT_RATING = "/api/v1/ratings/events/{eventId}"
VENUE_RATING = "/api/v1/ratings/venues/{venueId}"
VENUE_RATINGS = "/api/v1/ratings/venues"


def assert_matches_spec(resp: Response, method: str, path: str) -> None:
    """`resp` came from `method path` (a path template from the spec) and is documented there."""
    responses = SPEC["paths"][path][method]["responses"]
    status = str(resp.status_code)
    assert status in responses, f"{method.upper()} {path} answered undocumented {status}"

    content = responses[status].get("content")
    if content is None:
        assert resp.content == b"", f"{method.upper()} {path} {status} should have no body"
        return
    media_type = resp.headers["content-type"].split(";")[0]
    assert media_type in content, f"{method.upper()} {path} {status} answered {media_type}"
    _validator(content[media_type]["schema"]).validate(resp.json())


def _validator(schema: dict[str, Any]) -> Draft202012Validator:
    # The spec's $refs point at #/components/..., so resolve them from the schema's own root.
    return Draft202012Validator({**schema, "components": SPEC["components"]})


@pytest.fixture
def review_id(seed: Seed) -> str:
    event_id, venue_id = seed.ended_event()
    return str(seed.review(uuid4(), event_id, Target.VENUE, venue_id, rating=4, content="Nice"))


def test_reads(client: TestClient, seed: Seed, review_id: str):
    event_id, venue_id = seed.ended_event()
    seed.review(uuid4(), event_id, Target.EVENT, rating=5)
    calls = [
        (REVIEW, f"{REVIEWS}/{review_id}"),  # 200
        (REVIEW, f"{REVIEWS}/{uuid4()}"),  # 404
        (REVIEW, f"{REVIEWS}/not-a-uuid"),  # 400
        (REVIEWS, f"{REVIEWS}?eventId={event_id}"),  # 200
        (REVIEWS, f"{REVIEWS}?target=PROMOTER"),  # 400
        (EVENT_RATING, f"/api/v1/ratings/events/{event_id}"),  # 200 with reviews
        (EVENT_RATING, f"/api/v1/ratings/events/{uuid4()}"),  # 200 without
        (EVENT_RATING, "/api/v1/ratings/events/abc"),  # 400
        (VENUE_RATING, f"/api/v1/ratings/venues/{venue_id}"),  # 200
        (VENUE_RATING, "/api/v1/ratings/venues/abc"),  # 400
        (VENUE_RATINGS, VENUE_RATINGS),  # 200
    ]
    for path, url in calls:
        assert_matches_spec(client.get(url), "get", path)


def test_create(client: TestClient, seed: Seed, tickets: FakeTickets):
    event_id, _ = seed.ended_event()
    user = user_headers(uuid4())

    for resp in (
        client.post(REVIEWS, json=body(event_id), headers=user),  # 201
        client.post(REVIEWS, json=body(event_id), headers=user),  # 409
        client.post(REVIEWS, json=body(uuid4()), headers=user),  # 422
        client.post(REVIEWS, json={"rating": 9}, headers=user),  # 400
        client.post(REVIEWS, json=body(event_id)),  # 401
    ):
        assert_matches_spec(resp, "post", REVIEWS)

    tickets.result = False
    resp = client.post(REVIEWS, json=body(event_id, Target.VENUE), headers=user)  # 403
    assert_matches_spec(resp, "post", REVIEWS)

    tickets.result = TicketsUnavailable
    resp = client.post(REVIEWS, json=body(event_id, Target.VENUE), headers=user)  # 503
    assert_matches_spec(resp, "post", REVIEWS)


def test_update_and_delete(client: TestClient, review_id: str):
    url = f"{REVIEWS}/{review_id}"
    stranger = user_headers(uuid4())

    for method, resp in (
        ("patch", client.patch(url, json={"rating": 5}, headers=stranger)),  # 403
        ("patch", client.patch(url, json={}, headers=stranger)),  # 400
        ("patch", client.patch(f"{REVIEWS}/{uuid4()}", json={"rating": 5}, headers=stranger)),
        ("delete", client.delete(url, headers=stranger)),  # 403
        ("delete", client.delete(url)),  # 401
        ("delete", client.delete(url, headers=user_headers(uuid4(), "admin"))),  # 204
        ("delete", client.delete(url, headers=stranger)),  # 404
    ):
        assert_matches_spec(resp, method, REVIEW)


def test_login_check_unavailable(client: TestClient, review_id: str, unreachable_keys: None):
    url = f"{REVIEWS}/{review_id}"
    user = user_headers(uuid4())

    for method, resp in (
        ("patch", client.patch(url, json={"rating": 5}, headers=user)),  # 503
        ("delete", client.delete(url, headers=user)),  # 503
    ):
        assert_matches_spec(resp, method, REVIEW)


def test_spec_documents_status_codes_the_calls_cover():
    """If an endpoint gains a status, extend the calls above so it is checked too."""
    documented = {
        (method, path, status)
        for path in (REVIEWS, REVIEW, EVENT_RATING, VENUE_RATING, VENUE_RATINGS)
        for method, operation in SPEC["paths"][path].items()
        for status in operation["responses"]
    }
    assert documented == {
        ("get", REVIEWS, "200"),
        ("get", REVIEWS, "400"),
        ("post", REVIEWS, "201"),
        ("post", REVIEWS, "400"),
        ("post", REVIEWS, "401"),
        ("post", REVIEWS, "403"),
        ("post", REVIEWS, "409"),
        ("post", REVIEWS, "422"),
        ("post", REVIEWS, "503"),
        ("get", REVIEW, "200"),
        ("get", REVIEW, "400"),
        ("get", REVIEW, "404"),
        ("patch", REVIEW, "200"),
        ("patch", REVIEW, "400"),
        ("patch", REVIEW, "401"),
        ("patch", REVIEW, "403"),
        ("patch", REVIEW, "404"),
        ("patch", REVIEW, "503"),
        ("delete", REVIEW, "204"),
        ("delete", REVIEW, "400"),
        ("delete", REVIEW, "401"),
        ("delete", REVIEW, "403"),
        ("delete", REVIEW, "404"),
        ("delete", REVIEW, "503"),
        ("get", EVENT_RATING, "200"),
        ("get", EVENT_RATING, "400"),
        ("get", VENUE_RATING, "200"),
        ("get", VENUE_RATING, "400"),
        ("get", VENUE_RATINGS, "200"),
    }
