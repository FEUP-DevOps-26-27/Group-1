from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Path, Query, status

from review_service.models import Target
from review_service.schemas import Review, ReviewCreate, ReviewUpdate, Role, problems

router = APIRouter(prefix="/api/v1/reviews", tags=["reviews"])

# Identity forwarded by the Gateway (G4) after it validates the user's JWT.
UserId = Annotated[UUID, Header(alias="X-User-Id")]
UserRole = Annotated[Role, Header(alias="X-User-Role")]
ReviewId = Annotated[UUID, Path(alias="reviewId")]


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses=problems(
        "VALIDATION_ERROR",
        "UNAUTHENTICATED",
        "NOT_ATTENDEE",
        "ALREADY_REVIEWED",
        "EVENT_NOT_ENDED",
        "EVENT_CANCELLED",
        "TICKETS_UNAVAILABLE",
    ),
)
async def create_review(body: ReviewCreate, user_id: UserId, role: UserRole) -> Review:
    """Review an ended Event, or its Venue (`target: VENUE`; venueId comes from event.ended)."""
    raise NotImplementedError


@router.get("")
async def list_reviews(
    event_id: Annotated[UUID | None, Query(alias="eventId")] = None,
    venue_id: Annotated[UUID | None, Query(alias="venueId")] = None,
    user_id: Annotated[UUID | None, Query(alias="userId")] = None,
    target: Target | None = None,
) -> list[Review]:
    """List reviews, newest first. Filters are optional and combinable."""
    raise NotImplementedError


@router.get("/{reviewId}", responses=problems("VALIDATION_ERROR", "REVIEW_NOT_FOUND"))
async def get_review(review_id: ReviewId) -> Review:
    """Get one review."""
    raise NotImplementedError


@router.patch(
    "/{reviewId}",
    responses=problems("VALIDATION_ERROR", "UNAUTHENTICATED", "NOT_AUTHOR", "REVIEW_NOT_FOUND"),
)
async def update_review(
    review_id: ReviewId, body: ReviewUpdate, user_id: UserId, role: UserRole
) -> Review:
    """Edit rating and/or comment. Author only."""
    raise NotImplementedError


@router.delete(
    "/{reviewId}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=problems("UNAUTHENTICATED", "NOT_AUTHOR", "REVIEW_NOT_FOUND"),
)
async def delete_review(review_id: ReviewId, user_id: UserId, role: UserRole) -> None:
    """Delete a review. Author or ADMIN (moderation)."""
    raise NotImplementedError
