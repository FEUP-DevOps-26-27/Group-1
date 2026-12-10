from uuid import uuid4

from conftest import user_headers
from fastapi.testclient import TestClient


def test_openapi_documents_every_endpoint(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert {(method.upper(), path) for path, ops in paths.items() for method in ops} == {
        ("POST", "/api/v1/reviews"),
        ("GET", "/api/v1/reviews"),
        ("GET", "/api/v1/reviews/{reviewId}"),
        ("PATCH", "/api/v1/reviews/{reviewId}"),
        ("DELETE", "/api/v1/reviews/{reviewId}"),
        ("GET", "/api/v1/ratings/events/{eventId}"),
        ("GET", "/api/v1/ratings/venues/{venueId}"),
        ("GET", "/api/v1/ratings/venues"),
        ("GET", "/health"),
    }


def test_unimplemented_endpoint_returns_501(client: TestClient) -> None:
    response = client.patch(
        f"/api/v1/reviews/{uuid4()}", json={"rating": 5}, headers=user_headers(uuid4())
    )
    assert response.status_code == 501
    assert response.headers["content-type"] == "application/problem+json"


def test_health_reaches_database(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "UP", "checks": {"db": "UP"}}
