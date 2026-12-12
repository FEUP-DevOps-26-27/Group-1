"""Every error is an RFC 7807 problem (report §5.2.4), including the framework's own."""

from collections.abc import Iterator

import pytest
from conftest import assert_problem
from fastapi import FastAPI
from fastapi.testclient import TestClient

from review_service.errors import ERRORS, ApiError, install_error_handlers, problems


@pytest.fixture(scope="module")
def bare() -> Iterator[TestClient]:
    """A throwaway app with our handlers, so failing routes stay out of the real one."""
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/crash")
    async def crash() -> None:
        raise RuntimeError("password=hunter2")

    @app.get("/conflict")
    async def conflict() -> None:
        raise ApiError("ALREADY_REVIEWED", "You already reviewed this event")

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def test_api_error_uses_the_catalogue(bare: TestClient):
    resp = bare.get("/conflict")

    assert_problem(resp, 409, "ALREADY_REVIEWED")
    assert resp.json() == {
        "title": "Already reviewed",
        "status": 409,
        "code": "ALREADY_REVIEWED",
        "detail": "You already reviewed this event",
    }


def test_unexpected_error_is_500_without_internals(bare: TestClient):
    resp = bare.get("/crash")

    assert_problem(resp, 500, "INTERNAL_ERROR")
    assert "hunter2" not in resp.text


def test_unknown_path_is_404_problem(client: TestClient):
    assert_problem(client.get("/api/v1/nothing-here"), 404, "NOT_FOUND")


def test_wrong_method_is_405_problem_with_allow(client: TestClient):
    resp = client.put("/api/v1/ratings/venues")

    assert_problem(resp, 405, "METHOD_NOT_ALLOWED")
    assert resp.headers["allow"] == "GET"


def test_problems_groups_codes_by_status_with_examples():
    responses = problems("NOT_ATTENDEE", "NOT_AUTHOR", "REVIEW_NOT_FOUND")

    assert set(responses) == {403, 404}
    assert responses[403]["description"] == "NOT_ATTENDEE | NOT_AUTHOR"
    examples = responses[403]["content"]["application/problem+json"]["examples"]
    assert examples["NOT_AUTHOR"]["value"] == {
        "title": "Not the author",
        "status": 403,
        "code": "NOT_AUTHOR",
    }


def test_catalogue_statuses_are_errors():
    assert all(400 <= error.status < 600 for error in ERRORS.values())
