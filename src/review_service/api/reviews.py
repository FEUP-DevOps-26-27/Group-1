from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, status

from review_service import queries
from review_service.auth import CurrentUser
from review_service.db import SessionDep
from review_service.errors import ApiError, problems
from review_service.schemas import Review, ReviewCreate, ReviewFilters, ReviewUpdate

router = APIRouter(prefix="/api/v1/reviews", tags=["reviews"])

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
async def create_review(body: ReviewCreate, user: CurrentUser) -> Review:
    """Review an ended Event, or its Venue (`target: VENUE`; venueId comes from event.ended)."""
    raise NotImplementedError


@router.get("", responses=problems("VALIDATION_ERROR"))
async def list_reviews(
    filters: Annotated[ReviewFilters, Query()], session: SessionDep
) -> list[Review]:
    """List reviews, newest first. Filters are optional and combinable; none lists every review.

    For example `userId` for a user's reviews, or `eventId` with `target=EVENT` for an Event's.
    """
    return await queries.list_reviews(session, filters)


@router.get("/{reviewId}", responses=problems("VALIDATION_ERROR", "REVIEW_NOT_FOUND"))
async def get_review(review_id: ReviewId, session: SessionDep) -> Review:
    """Get one review."""
    review = await queries.get_review(session, review_id)
    if review is None:
        raise ApiError("REVIEW_NOT_FOUND", f"No review with id {review_id}")
    return review


@router.patch(
    "/{reviewId}",
    responses=problems("VALIDATION_ERROR", "UNAUTHENTICATED", "NOT_AUTHOR", "REVIEW_NOT_FOUND"),
)
async def update_review(review_id: ReviewId, body: ReviewUpdate, user: CurrentUser) -> Review:
    """Edit rating and/or comment. Author only."""
    raise NotImplementedError


@router.delete(
    "/{reviewId}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=problems("VALIDATION_ERROR", "UNAUTHENTICATED", "NOT_AUTHOR", "REVIEW_NOT_FOUND"),
)
async def delete_review(review_id: ReviewId, user: CurrentUser) -> None:
    """Delete a review. Author or ADMIN (moderation)."""
    raise NotImplementedError
