"""API contract (report §5.2): camelCase JSON, RFC 7807 errors."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from review_service.models import Target


class Role(StrEnum):
    USER = "USER"
    ADMIN = "ADMIN"


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, from_attributes=True)


Stars = Annotated[int, Field(ge=1, le=5, strict=True)]  # JSON "4" or true is not a rating
Comment = Annotated[str, Field(max_length=2000)]


class ReviewCreate(CamelModel):
    event_id: UUID
    target: Target
    rating: Stars
    content: Comment | None = None


class ReviewUpdate(CamelModel):
    """`eventId`, `target` and anything unknown are rejected: a review can't be moved (§5.2.3)."""

    model_config = ConfigDict(extra="forbid")

    rating: Stars | None = None
    content: Comment | None = Field(None, description="`null` removes the comment")


class Review(CamelModel):
    review_id: UUID
    event_id: UUID
    target: Target
    venue_id: UUID | None
    user_id: UUID
    rating: int
    content: str | None
    created_at: datetime
    updated_at: datetime | None


class Rating(CamelModel):
    average: float | None = Field(description="One decimal place; null when count is 0")
    count: int
    distribution: dict[str, int] = Field(examples=[{"1": 2, "2": 3, "3": 5, "4": 18, "5": 29}])
    stamped_at: datetime


class EventRating(Rating):
    event_id: UUID


class VenueRating(Rating):
    venue_id: UUID


class VenueRatingSummary(CamelModel):
    venue_id: UUID
    average: float
    count: int
    stamped_at: datetime


class Health(BaseModel):
    status: Literal["UP", "DOWN"]
    checks: dict[str, Literal["UP", "DOWN"]]


class Problem(BaseModel):
    title: str
    status: int
    code: str
    detail: str | None = None


ERRORS = {
    "VALIDATION_ERROR": 400,
    "UNAUTHENTICATED": 401,
    "NOT_ATTENDEE": 403,
    "NOT_AUTHOR": 403,
    "FORBIDDEN": 403,
    "REVIEW_NOT_FOUND": 404,
    "DEAD_LETTER_NOT_FOUND": 404,
    "ALREADY_REVIEWED": 409,
    "ALREADY_RESOLVED": 409,
    "EVENT_NOT_ENDED": 422,
    "EVENT_CANCELLED": 422,
    "INTERNAL_ERROR": 500,
    "REPLAY_FAILED": 502,
    "TICKETS_UNAVAILABLE": 503,
}
_PROBLEM = {"application/problem+json": {"schema": Problem.model_json_schema()}}


def problems(*codes: str) -> dict[int | str, dict[str, Any]]:
    """OpenAPI `responses` documenting the given error codes, grouped by HTTP status."""
    by_status: dict[int | str, list[str]] = {}
    for code in codes:
        by_status.setdefault(ERRORS[code], []).append(code)
    return {s: {"description": " | ".join(c), "content": _PROBLEM} for s, c in by_status.items()}
