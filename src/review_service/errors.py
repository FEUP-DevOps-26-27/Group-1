"""Domain errors rendered as RFC 7807 `application/problem+json` (report §5.2.4)."""

from fastapi import Request
from fastapi.responses import JSONResponse

from review_service.schemas import ERRORS, Problem

TITLES = {
    "VALIDATION_ERROR": "Validation error",
    "UNAUTHENTICATED": "Unauthenticated",
    "NOT_ATTENDEE": "Not an attendee",
    "NOT_AUTHOR": "Not the author",
    "FORBIDDEN": "Forbidden",
    "REVIEW_NOT_FOUND": "Review not found",
    "DEAD_LETTER_NOT_FOUND": "Dead-letter message not found",
    "ALREADY_REVIEWED": "Already reviewed",
    "ALREADY_RESOLVED": "Already resolved",
    "EVENT_NOT_ENDED": "Event not ended",
    "EVENT_CANCELLED": "Event cancelled",
    "INTERNAL_ERROR": "Internal error",
    "REPLAY_FAILED": "Replay failed",
    "TICKETS_UNAVAILABLE": "Tickets unavailable",
}


class ApiError(Exception):
    """Raise with a code from `schemas.ERRORS`; the status and title come from the tables."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.status = ERRORS[code]


async def api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
    problem = Problem(title=TITLES[exc.code], status=exc.status, code=exc.code, detail=exc.detail)
    return JSONResponse(
        problem.model_dump(),
        status_code=exc.status,
        media_type="application/problem+json",
    )
