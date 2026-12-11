"""Aggregate ratings (report §5.2.3). Read-only and never 404: no reviews gives a count of 0.

Other services may call these directly with `X-Service-Name` (e.g. Places with `places`). The
header only names the caller; it grants nothing, since reads need no identity.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path

from review_service import queries
from review_service.db import SessionDep
from review_service.errors import problems
from review_service.schemas import EventRating, VenueRating, VenueRatingSummary

router = APIRouter(prefix="/api/v1/ratings", tags=["ratings"])

EventId = Annotated[UUID, Path(alias="eventId")]
VenueId = Annotated[UUID, Path(alias="venueId")]


@router.get("/events/{eventId}", responses=problems("VALIDATION_ERROR"))
async def get_event_rating(event_id: EventId, session: SessionDep) -> EventRating:
    """Aggregate rating of an Event, from the reviews with target EVENT."""
    return await queries.event_rating(session, event_id)


@router.get("/venues")
async def list_venue_ratings(session: SessionDep) -> list[VenueRatingSummary]:
    """Ratings of every Venue with at least one review, in one call.

    Places (G5) refreshes its copy from this every 5 minutes. A Venue missing from the list has
    no reviews, which also happens when its last review is deleted.
    """
    return await queries.venue_ratings(session)


@router.get("/venues/{venueId}", responses=problems("VALIDATION_ERROR"))
async def get_venue_rating(venue_id: VenueId, session: SessionDep) -> VenueRating:
    """Aggregate rating of a Venue, from the reviews with target VENUE, across all its Events."""
    return await queries.venue_rating(session, venue_id)
