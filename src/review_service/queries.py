"""The service's queries (report §3): reading reviews and computing ratings.

Ratings are never stored. They are computed from `reviews` on every request (report §4.1), so they
are always consistent with the reviews and there is no cache to invalidate.

None of these queries calls another service: reads keep working when Tickets (G3) or
Notifications (G4) are down (NFR1).
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import TypedDict
from uuid import UUID

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from review_service.models import Review, Target
from review_service.schemas import EventRating, ReviewFilters, VenueRating, VenueRatingSummary

STARS = range(1, 6)

# Postgres rounds numerics half away from zero: 4.25 -> 4.3.
_average = func.round(func.avg(Review.rating), 1)


class RatingFields(TypedDict):
    """What an Event's and a Venue's rating have in common (`schemas.Rating`)."""

    average: float | None
    count: int
    distribution: dict[str, int]
    stamped_at: datetime


async def get_review(session: AsyncSession, review_id: UUID) -> Review | None:
    return await session.get(Review, review_id)


async def list_reviews(session: AsyncSession, filters: ReviewFilters) -> Sequence[Review]:
    """Reviews matching every given filter, newest first."""
    wanted = [
        (Review.event_id, filters.event_id),
        (Review.venue_id, filters.venue_id),
        (Review.user_id, filters.user_id),
        (Review.target, filters.target),
    ]
    query = (
        select(Review)
        .where(*(column == value for column, value in wanted if value is not None))
        .order_by(Review.created_at.desc(), Review.review_id)
    )
    return (await session.scalars(query)).all()


async def event_rating(session: AsyncSession, event_id: UUID) -> EventRating:
    """Aggregate of the reviews of an Event (target EVENT)."""
    rating = await _rating(session, Review.target == Target.EVENT, Review.event_id == event_id)
    return EventRating(event_id=event_id, **rating)


async def venue_rating(session: AsyncSession, venue_id: UUID) -> VenueRating:
    """Aggregate of the reviews of a Venue (target VENUE), across every Event held there."""
    rating = await _rating(session, Review.target == Target.VENUE, Review.venue_id == venue_id)
    return VenueRating(venue_id=venue_id, **rating)


async def venue_ratings(session: AsyncSession) -> list[VenueRatingSummary]:
    """Every Venue with at least one review, in one query (Places refreshes from this)."""
    query = (
        select(Review.venue_id, _average, func.count())
        .where(Review.target == Target.VENUE, Review.venue_id.is_not(None))
        .group_by(Review.venue_id)
        .order_by(Review.venue_id)
    )
    stamped_at = _now()
    return [
        VenueRatingSummary(
            venue_id=venue_id, average=float(average), count=count, stamped_at=stamped_at
        )
        for venue_id, average, count in await session.execute(query)
    ]


async def _rating(session: AsyncSession, *conditions: ColumnElement[bool]) -> RatingFields:
    """Count, average and per-star distribution of the matching reviews, in one query."""
    query = select(
        func.count(),
        _average,
        *(func.count().filter(Review.rating == stars) for stars in STARS),
    ).where(*conditions)
    count, average, *per_star = (await session.execute(query)).one()
    return RatingFields(
        average=_to_float(average),
        count=count,
        distribution={str(stars): n for stars, n in zip(STARS, per_star, strict=True)},
        stamped_at=_now(),
    )


def _to_float(average: Decimal | None) -> float | None:
    return None if average is None else float(average)


def _now() -> datetime:
    return datetime.now(UTC)
