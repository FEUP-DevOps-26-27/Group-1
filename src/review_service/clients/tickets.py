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

We only use userId; other fields may be added freely.
"""

import logging
from functools import lru_cache
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from review_service.config import settings

logger = logging.getLogger(__name__)


class TicketsUnavailable(Exception):
    """Tickets could not answer (timeout, connection error, bad response): attendance unknown."""


class _Ticket(BaseModel):
    """The one field we use; other fields are ignored."""

    user_id: UUID = Field(alias="userId")


_TICKETS = TypeAdapter(list[_Ticket])


# The whole attendee list of an Event can take G3 much longer than one user's check (a big Event,
# or G3 waking up from Render's free tier), and nobody is waiting on it: the invitation job asks.
# With the client's own timeout (2 s, for POST /reviews) a big Event would never be invited.
LIST_TIMEOUT_S = 15.0


class TicketsClient:
    def __init__(
        self,
        base_url: str | None,
        timeout: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._configured = bool(base_url)  # TICKETS_URL unset: every call is "unavailable"
        self._http = httpx.AsyncClient(
            base_url=base_url or "",
            timeout=timeout,
            transport=transport,
            headers={"X-Service-Name": "reviews"},
        )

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
        """The tickets matching `filters` and validated at the door. `timeout` replaces the
        client's own for this request."""
        if not self._configured:
            raise TicketsUnavailable("TICKETS_URL is not set")
        params = {name: str(value) for name, value in filters.items()} | {"status": "VALIDATED"}
        try:
            response = await self._http.get(
                "/api/v1/tickets",
                params=params,
                timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
            )
        except httpx.HTTPError as exc:  # timeouts, connection errors, ...
            raise TicketsUnavailable(f"Tickets request failed: {exc!r}") from exc

        if response.status_code >= 400:
            # 5xx is an outage. A 4xx means our assumed contract is wrong; either way we can't
            # verify attendance, so don't guess.
            level = logging.ERROR if response.status_code < 500 else logging.WARNING
            logger.log(level, "Tickets answered %s", response.status_code)
            raise TicketsUnavailable(f"Tickets answered {response.status_code}")

        try:
            tickets = response.json()
        except ValueError as exc:
            raise TicketsUnavailable("Tickets answered with invalid JSON") from exc
        if not isinstance(tickets, list):
            raise TicketsUnavailable("Tickets answered with an unexpected body")
        return tickets

    async def aclose(self) -> None:
        await self._http.aclose()


@lru_cache
def get_tickets_client() -> TicketsClient:
    """FastAPI dependency, built once from the settings. Tests override it with a fake."""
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
