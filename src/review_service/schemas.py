"""API contract (report §5.2): camelCase JSON. Errors are in `errors.py`.

Field examples feed the Swagger UI at `/docs`.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from review_service.models import Target


class Role(StrEnum):
    USER = "USER"
    ADMIN = "ADMIN"


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, from_attributes=True)


ReviewId = Annotated[UUID, Field(examples=["9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"])]
EventId = Annotated[UUID, Field(examples=["4d1e8f0b-2c3a-4b5d-8e9f-0a1b2c3d4e5f"])]
VenueId = Annotated[UUID, Field(examples=["b2c3d4e5-6f7a-4b8c-9d0e-1f2a3b4c5d6e"])]
UserId = Annotated[UUID, Field(examples=["c3d2e1f0-9a8b-4c7d-8e6f-5a4b3c2d1e0f"])]
Stars = Annotated[int, Field(strict=True, ge=1, le=5, examples=[4])]
Comment = Annotated[str, Field(max_length=2000, examples=["Great acoustics, easy to get to."])]
Average = Annotated[float, Field(description="One decimal place", examples=[4.3])]
StampedAt = Annotated[
    datetime, Field(description="When the rating was computed", examples=["2026-11-16T13:00:00Z"])
]


class ReviewCreate(CamelModel):
    event_id: EventId
    target: Target
    rating: Stars
    content: Comment | None = None


class ReviewUpdate(CamelModel):
    """`eventId`, `target` and anything unknown are rejected: a review can't be moved (§5.2.3)."""

    model_config = ConfigDict(extra="forbid")

    rating: Stars | None = None
    content: Comment | None = Field(None, description="`null` removes the comment")


class ReviewFilters(CamelModel):
    """Query of `GET /reviews`. Every filter is optional; an unknown one is a 400."""

    model_config = ConfigDict(extra="forbid")

    event_id: EventId | None = None
    venue_id: VenueId | None = None
    user_id: UserId | None = None
    target: Target | None = None


class Review(CamelModel):
    review_id: ReviewId
    event_id: EventId
    target: Target
    venue_id: VenueId | None = Field(description="Set when target is VENUE, from event.ended")
    user_id: UserId = Field(description="Author, taken from the authenticated identity")
    rating: Stars
    content: Comment | None
    created_at: datetime
    updated_at: datetime | None = Field(description="`null` if never edited")


class Rating(CamelModel):
    average: Average | None = Field(description="One decimal place; `null` when count is 0")
    count: int = Field(examples=[57])
    distribution: dict[str, int] = Field(
        description="Reviews per star, always with the keys 1 to 5",
        examples=[{"1": 2, "2": 3, "3": 5, "4": 18, "5": 29}],
    )
    stamped_at: StampedAt


class EventRating(Rating):
    event_id: EventId


class VenueRating(Rating):
    venue_id: VenueId


class VenueRatingSummary(CamelModel):
    venue_id: VenueId
    average: Average
    count: int = Field(description="At least 1: venues without reviews are left out", examples=[57])
    stamped_at: StampedAt


class Health(BaseModel):
    status: Literal["UP", "DOWN"]
    checks: dict[str, Literal["UP", "DOWN"]]


class Problem(BaseModel):
    """RFC 7807 problem details, with the report's `code` (§5.2.4)."""

    title: str = Field(examples=["Review not found"])
    status: int = Field(examples=[404])
    code: str = Field(examples=["REVIEW_NOT_FOUND"])
    detail: str | None = Field(None, examples=["No review with this id"])
