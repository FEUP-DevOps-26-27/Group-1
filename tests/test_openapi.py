"""The OpenAPI document is valid, matches the code, and documents our errors (rubric I2)."""

import json
from pathlib import Path
from typing import Any

import pytest
from openapi_spec_validator import validate

from review_service.main import app

COMMITTED = Path(__file__).parents[1] / "openapi.json"


@pytest.fixture(scope="module")
def document() -> dict[str, Any]:
    return app.openapi()


def operations(document: dict[str, Any]):
    for path, methods in document["paths"].items():
        for method, operation in methods.items():
            yield f"{method.upper()} {path}", operation


def test_document_is_valid(document: dict[str, Any]):
    validate(document)


def test_committed_openapi_json_is_up_to_date(document: dict[str, Any]):
    assert json.loads(COMMITTED.read_text()) == document, "Run `make openapi` and commit the file"


def test_no_operation_documents_fastapi_422(document: dict[str, Any]):
    """Invalid input is a 400 VALIDATION_ERROR problem, so FastAPI's 422 must not be documented."""
    assert [name for name, op in operations(document) if "422" in op["responses"]] == [
        "POST /api/v1/reviews"  # 422 EVENT_NOT_ENDED / EVENT_CANCELLED, ours
    ]
    assert "HTTPValidationError" not in document["components"]["schemas"]


def test_every_operation_with_input_documents_400(document: dict[str, Any]):
    for name, operation in operations(document):
        if operation.get("parameters") or operation.get("requestBody"):
            assert "400" in operation["responses"], name


def test_error_responses_are_problems(document: dict[str, Any]):
    for name, operation in operations(document):
        for status, response in operation["responses"].items():
            if int(status) >= 400 and name != "GET /health":
                assert list(response["content"]) == ["application/problem+json"], (name, status)
