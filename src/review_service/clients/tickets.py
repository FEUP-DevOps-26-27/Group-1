"""Client for G3 Tickets (report §5.3.1): who attended an Event.

G3's contract is "still up to change" (§5.3), so all URL building and response parsing stays in
this module. An attendee has a ticket for the Event validated at the door, and one endpoint
answers both of our questions:

    GET /api/v1/tickets?eventId={eventId}&userId={userId}&status=VALIDATED
      -> `has_attended`, on POST /reviews: did this user attend? (an empty list = no)

    GET /api/v1/tickets?eventId={eventId}&status=VALIDATED
      -> `list_attendees`, for the review invitations: everyone who attended

    200 OK
    [{"ticketId": "...", "eventId": "...", "userId": "...", "status": "VALIDATED", ...}]

We only use userId; other fields may be added freely. Every request has a timeout and goes
through a circuit breaker (clients/http.py).
"""

import logging
from functools import lru_cache
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from review_service.clients.http import ServiceClient, ServiceUnavailable
from review_service.config import settings

logger = logging.getLogger(__name__)


class TicketsUnavailable(ServiceUnavailable):
    """Tickets could not answer (timeout, connection error, bad response, circuit open):
    attendance unknown."""


class _Ticket(BaseModel):
    """The one field we use; other fields are ignored."""

    user_id: UUID = Field(alias="userId")


_TICKETS = TypeAdapter(list[_Ticket])


# The whole attendee list of an Event can take G3 much longer than one user's check (a big Event,
# or G3 waking up from Render's free tier), and nobody is waiting on it: the invitation job asks.
# With the client's own deadline (2 s, for POST /reviews) a big Event would never be invited, and
# every try would count towards opening the circuit that POST /reviews shares.
LIST_TIMEOUT_S = 15.0


class TicketsClient(ServiceClient):
    service = "Tickets"
    url_setting = "TICKETS_URL"
    unavailable = TicketsUnavailable

    async def has_attended(self, event_id: UUID, user_id: UUID) -> bool:
        """True if the user has a ticket validated at the door for the event."""
        return bool(await self._validated_tickets(eventId=event_id, userId=user_id))

    async def list_attendees(self, event_id: UUID) -> set[UUID]:
        """Every user with a ticket validated at the door for the event, once each."""
        tickets = await self._validated_tickets(timeout=LIST_TIMEOUT_S, eventId=event_id)
        try:
            return {ticket.user_id for ticket in _TICKETS.validate_python(tickets)}
        except ValidationError as exc:
            # Don't guess who attended from a partial list: retried on the next run.
            logger.error("Tickets answered tickets without a valid userId: %s", exc)
            raise TicketsUnavailable("Tickets answered tickets without a valid userId") from exc

    async def _validated_tickets(self, timeout: float | None = None, **filters: UUID) -> list[Any]:
        params = {name: str(value) for name, value in filters.items()} | {"status": "VALIDATED"}
        response = await self._request("GET", "/api/v1/tickets", timeout=timeout, params=params)
        try:
            tickets = response.json()
        except ValueError as exc:
            raise TicketsUnavailable("Tickets answered with invalid JSON") from exc
        if not isinstance(tickets, list):
            raise TicketsUnavailable("Tickets answered with an unexpected body")
        return tickets


@lru_cache
def get_tickets_client() -> TicketsClient:
    """FastAPI dependency, built once from the settings and shared with the invitation job, so
    both see the same circuit breaker. Tests override it with a fake."""
    if not settings.tickets_url:
        logger.error(
            "TICKETS_URL is not set: attendance can't be checked, so POST /reviews answers 503"
        )
    return TicketsClient(settings.tickets_url, settings.tickets_timeout_s)


async def close_tickets_client() -> None:
    """Close the shared client if one was created; called from the app's lifespan."""
    if get_tickets_client.cache_info().currsize:
        await get_tickets_client().aclose()
        get_tickets_client.cache_clear()
