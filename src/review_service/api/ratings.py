from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path

from review_service.schemas import EventRating, VenueRating, VenueRatingSummary

router = APIRouter(prefix="/api/v1/ratings", tags=["ratings"])


@router.get("/events/{eventId}")
async def get_event_rating(event_id: Annotated[UUID, Path(alias="eventId")]) -> EventRating:
    """Aggregate rating of an Event (target = EVENT). Never 404: no reviews gives count 0."""
    raise NotImplementedError


@router.get("/venues")
async def list_venue_ratings() -> list[VenueRatingSummary]:
    """Ratings of every Venue with at least one review, in one call (for Places, G5)."""
    raise NotImplementedError


@router.get("/venues/{venueId}")
async def get_venue_rating(venue_id: Annotated[UUID, Path(alias="venueId")]) -> VenueRating:
    """Aggregate rating of a Venue across every Event held there. Never 404."""
    raise NotImplementedError
