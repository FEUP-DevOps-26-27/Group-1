"""Every error the API returns is an RFC 7807 problem in the report's shape (§5.2.4).

`ERRORS` is the one catalogue of error codes. Routes raise `ApiError(code, detail)` and document
the codes they can return with `problems(...)`; the handlers installed by
`install_error_handlers` turn everything else (bad input, unknown routes, crashes) into the same
`application/problem+json` body.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from review_service.schemas import Problem

PROBLEM_JSON = "application/problem+json"
PROBLEM_SCHEMA = Problem.model_json_schema()


@dataclass(frozen=True)
class ErrorType:
    status: int
    title: str


ERRORS: dict[str, ErrorType] = {
    "VALIDATION_ERROR": ErrorType(400, "Validation error"),
    "UNAUTHENTICATED": ErrorType(401, "Unauthenticated"),
    "NOT_ATTENDEE": ErrorType(403, "Not an attendee"),
    "NOT_AUTHOR": ErrorType(403, "Not the author"),
    "FORBIDDEN": ErrorType(403, "Forbidden"),
    "REVIEW_NOT_FOUND": ErrorType(404, "Review not found"),
    "DEAD_LETTER_NOT_FOUND": ErrorType(404, "Dead-letter message not found"),
    "ALREADY_REVIEWED": ErrorType(409, "Already reviewed"),
    "ALREADY_RESOLVED": ErrorType(409, "Already resolved"),
    "EVENT_NOT_ENDED": ErrorType(422, "Event not ended"),
    "EVENT_CANCELLED": ErrorType(422, "Event cancelled"),
    "INTERNAL_ERROR": ErrorType(500, "Internal error"),
    "REPLAY_FAILED": ErrorType(502, "Replay failed"),
    "AUTH_UNAVAILABLE": ErrorType(503, "Login check unavailable"),
    "TICKETS_UNAVAILABLE": ErrorType(503, "Tickets unavailable"),
}


class ApiError(Exception):
    """An expected failure. Raise with a code from `ERRORS` and a detail for the caller."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.status = ERRORS[code].status


def problem(
    status: int, title: str, code: str, detail: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    body = Problem(title=title, status=status, code=code, detail=detail)
    return JSONResponse(
        body.model_dump(), status_code=status, headers=headers, media_type=PROBLEM_JSON
    )


def problem_for(code: str, detail: str) -> JSONResponse:
    error = ERRORS[code]
    return problem(error.status, error.title, code, detail)


async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
    return problem_for(exc.code, exc.detail)


async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    """Bad input is a 400 VALIDATION_ERROR (report §5.2.4), not FastAPI's default 422."""
    return problem_for("VALIDATION_ERROR", describe_validation_errors(exc.errors()))


async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
    """Errors raised by the framework itself, such as an unknown path (404) or method (405)."""
    status = HTTPStatus(exc.status_code)
    return problem(int(status), status.phrase, status.name, str(exc.detail), exc.headers)


async def _unexpected_error(_: Request, __: Exception) -> JSONResponse:
    """Never leak internals. The server still logs the traceback."""
    return problem_for("INTERNAL_ERROR", "Unexpected error")


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(Exception, _unexpected_error)


def describe_validation_errors(errors: Sequence[Any]) -> str:
    """One line per invalid field, e.g. `rating: Input should be less than or equal to 5`."""
    return "; ".join(f"{_field(error['loc'])}: {error['msg']}" for error in errors)


def _field(location: Sequence[str | int]) -> str:
    # The first item says where the value came from (body, query, path, header).
    return ".".join(str(part) for part in location[1:]) or str(location[0])


def problems(*codes: str) -> dict[int | str, dict[str, Any]]:
    """OpenAPI `responses` for the given codes, grouped by status, with one example per code."""
    responses: dict[int | str, dict[str, Any]] = {}
    for code in codes:
        error = ERRORS[code]
        response = responses.setdefault(
            error.status,
            {"description": "", "content": {PROBLEM_JSON: {"schema": PROBLEM_SCHEMA}}},
        )
        examples = response["content"][PROBLEM_JSON].setdefault("examples", {})
        examples[code] = {"value": {"title": error.title, "status": error.status, "code": code}}
        response["description"] = " | ".join(examples)
    return responses
