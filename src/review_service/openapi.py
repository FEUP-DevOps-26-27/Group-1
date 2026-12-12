"""What the OpenAPI document and the Swagger UI (`/docs`) say about the API.

`make openapi` exports the document to `openapi.json`, and a test keeps the two in sync.
"""

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI

DESCRIPTION = """
Reviews (a 1-5 rating and an optional comment) of ended Events and their Venues, and the
aggregate rating of every Event and Venue. Group 1 of the Event Management system.

**Authentication.** Users reach the reviews through G4's Gateway (`$GATEWAY/reviews...`), which
forwards their login token unchanged. Writes need it as `Authorization: Bearer <token>`; this
service checks its signature against G4's public keys, its issuer, audience and expiry. The user is
the token's `sub`, and the `admin` role lets them delete any review and manage the dead-letter
queue. `X-User-*` headers are ignored. Reads need no token. Other services may call the reads
directly and name themselves in `X-Service-Name`, which grants nothing.

**Errors.** Every error is an RFC 7807 `application/problem+json` body with `title`, `status`,
`code` and an optional `detail`. Invalid input is `400 VALIDATION_ERROR`.
"""

TAGS = [
    {"name": "reviews", "description": "Write, edit, delete and read reviews."},
    {"name": "ratings", "description": "Aggregate ratings, computed from the reviews."},
    {
        "name": "admin",
        "description": "Dead-letter queue: list, replay or discard (`admin` role only).",
    },
    {"name": "ops", "description": "Probes for the orchestrator. Not exposed through the Gateway."},
]

SWAGGER_UI = {"displayRequestDuration": True, "tryItOutEnabled": True}

# FastAPI documents a 422 on every operation with input, but invalid input is a 400 problem here.
_FASTAPI_VALIDATION_SCHEMAS = ("HTTPValidationError", "ValidationError")
_FASTAPI_422_CONTENT = {
    "application/json": {"schema": {"$ref": "#/components/schemas/HTTPValidationError"}}
}


def use_problem_responses(app: FastAPI) -> None:
    """Remove FastAPI's default 422 responses from the generated document."""
    generate: Callable[[], dict[str, Any]] = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            document = generate()
            for path in document["paths"].values():
                for operation in path.values():
                    if _is_fastapi_validation_error(operation["responses"].get("422")):
                        del operation["responses"]["422"]
            schemas = document.get("components", {}).get("schemas", {})
            for name in _FASTAPI_VALIDATION_SCHEMAS:
                schemas.pop(name, None)
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]


def _is_fastapi_validation_error(response: dict[str, Any] | None) -> bool:
    """FastAPI's default 422, as opposed to one of ours such as EVENT_NOT_ENDED."""
    return response is not None and response.get("content") == _FASTAPI_422_CONTENT
