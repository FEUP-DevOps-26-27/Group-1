import logging
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Path, Query, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from review_service import models, queries
from review_service.auth import CurrentUser
from review_service.clients.tickets import TicketsClient, TicketsUnavailable, get_tickets_client
from review_service.db import SessionDep
from review_service.errors import ApiError, problems
from review_service.models import EventStatus, Target
from review_service.schemas import Review, ReviewCreate, ReviewFilters, ReviewUpdate, Role

router = APIRouter(prefix="/api/v1/reviews", tags=["reviews"])
logger = logging.getLogger(__name__)

ReviewId = Annotated[UUID, Path(alias="reviewId")]
TicketsDep = Annotated[TicketsClient, Depends(get_tickets_client)]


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
async def create_review(
    body: ReviewCreate,
    user: CurrentUser,
    session: SessionDep,
    tickets: TicketsDep,
    response: Response,
) -> Review:
    """Review an ended Event, or its Venue (`target: VENUE`; venueId comes from event.ended).

    Checks run in the order of report §5.2.3. The body is validated first (by FastAPI), and
    Tickets is only called once every check that uses our own DB has passed.
    """
    # The Event has ended, according to the local projection (never by calling G2).
    event = await session.get(models.ReviewableEvent, body.event_id)
    if event is None:
        raise ApiError("EVENT_NOT_ENDED", f"Event {body.event_id} has not ended")
    if event.status == EventStatus.CANCELLED:
        raise ApiError("EVENT_CANCELLED", f"Event {body.event_id} was cancelled")
    if body.target == Target.VENUE and event.venue_id is None:
        # Defensive: event.ended always carries a venueId (§5.1), so this should not happen.
        raise ApiError("EVENT_NOT_ENDED", f"Event {body.event_id} has no venue to review")

    # Not reviewed yet (FR7: one review per user, Event and target).
    already_reviewed = await session.scalar(
        select(models.Review.review_id).where(
            models.Review.user_id == user.user_id,
            models.Review.event_id == body.event_id,
            models.Review.target == body.target,
        )
    )
    if already_reviewed is not None:
        raise _already_reviewed()

    # Attended (NFR4).
    try:
        attended = await tickets.has_attended(body.event_id, user.user_id)
    except TicketsUnavailable as exc:
        raise ApiError(
            "TICKETS_UNAVAILABLE", "Tickets could not be reached to check attendance"
        ) from exc
    if not attended:
        raise ApiError(
            "NOT_ATTENDEE", f"The user has no ticket validated for event {body.event_id}"
        )

    review = models.Review(
        review_id=uuid4(),
        user_id=user.user_id,  # from the identity, never from the body (§6)
        event_id=body.event_id,
        target=body.target,
        venue_id=event.venue_id if body.target == Target.VENUE else None,  # from the projection
        rating=body.rating,
        content=body.content,
        created_at=datetime.now(UTC),
        updated_at=None,
    )
    session.add(review)
    try:
        await session.commit()
    except IntegrityError as exc:  # a parallel POST won the race on the unique constraint
        await session.rollback()
        raise _already_reviewed() from exc

    response.headers["Location"] = f"{router.prefix}/{review.review_id}"
    return Review.model_validate(review)


def _already_reviewed() -> ApiError:
    return ApiError("ALREADY_REVIEWED", "The user already reviewed this Event (or its Venue)")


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
        raise ApiError("REVIEW_NOT_FOUND", f"Review {review_id} does not exist")
    return review


@router.patch(
    "/{reviewId}",
    responses=problems("VALIDATION_ERROR", "UNAUTHENTICATED", "NOT_AUTHOR", "REVIEW_NOT_FOUND"),
)
async def update_review(
    review_id: ReviewId, body: ReviewUpdate, user: CurrentUser, session: SessionDep
) -> Review:
    """Edit rating and/or comment. Author only (ADMIN can delete, not edit).

    `"content": null` removes the comment; an omitted field is left as it is.
    """
    fields = body.model_fields_set
    if not fields:
        raise ApiError("VALIDATION_ERROR", "Send rating and/or content to change")
    if "rating" in fields and body.rating is None:
        raise ApiError("VALIDATION_ERROR", "rating cannot be null")

    review = await session.get(models.Review, review_id)
    if review is None:
        raise ApiError("REVIEW_NOT_FOUND", f"Review {review_id} does not exist")
    if review.user_id != user.user_id:
        raise ApiError("NOT_AUTHOR", "Only the author can edit this review")

    if "rating" in fields and body.rating is not None:
        review.rating = body.rating
    if "content" in fields:
        review.content = body.content
    review.updated_at = datetime.now(UTC)
    await session.commit()
    return Review.model_validate(review)


@router.delete(
    "/{reviewId}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=problems("VALIDATION_ERROR", "UNAUTHENTICATED", "NOT_AUTHOR", "REVIEW_NOT_FOUND"),
)
async def delete_review(review_id: ReviewId, user: CurrentUser, session: SessionDep) -> None:
    """Delete a review. Author or ADMIN (moderation, FR8)."""
    review = await session.get(models.Review, review_id)
    if review is None:
        raise ApiError("REVIEW_NOT_FOUND", f"Review {review_id} does not exist")
    is_author = review.user_id == user.user_id
    if not (is_author or user.role == Role.ADMIN):
        raise ApiError("NOT_AUTHOR", "Only the author or an admin can delete this review")

    await session.delete(review)
    await session.commit()
    if not is_author:
        logger.info(
            "Admin %s deleted review %s (author %s) on event %s",
            user.user_id,
            review_id,
            review.user_id,
            review.event_id,
        )
