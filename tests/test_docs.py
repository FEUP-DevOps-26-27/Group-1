"""/docs, /redoc and /openapi.json: open without DOCS_PASSWORD, behind HTTP Basic with it."""

import pytest
from fastapi.testclient import TestClient

from review_service.config import settings

PAGES = ["/docs", "/redoc", "/openapi.json"]


@pytest.mark.parametrize("path", PAGES)
def test_docs_are_open_without_a_password(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 200


@pytest.fixture
def protected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "docs_username", "docs")
    monkeypatch.setattr(settings, "docs_password", "s3cret")


@pytest.mark.usefixtures("protected")
@pytest.mark.parametrize("path", PAGES)
def test_docs_ask_for_a_login_when_a_password_is_set(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Basic")


@pytest.mark.usefixtures("protected")
@pytest.mark.parametrize("auth", [("docs", "wrong"), ("someone", "s3cret"), ("", "")])
def test_docs_refuse_wrong_credentials(client: TestClient, auth: tuple[str, str]) -> None:
    assert client.get("/docs", auth=auth).status_code == 401


@pytest.mark.usefixtures("protected")
@pytest.mark.parametrize("path", PAGES)
def test_docs_open_with_the_right_credentials(client: TestClient, path: str) -> None:
    assert client.get(path, auth=("docs", "s3cret")).status_code == 200


@pytest.mark.usefixtures("protected")
def test_the_password_only_protects_the_docs(client: TestClient) -> None:
    assert client.get("/api/v1/ratings/venues").status_code != 401  # 501 until WP2 merges
