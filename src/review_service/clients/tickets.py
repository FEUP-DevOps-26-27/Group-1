"""Client for G3 Tickets (report §5.3.1).

G3's contract is "still up to change" (§5.3), so all URL building and response parsing stays in
this module. WP5 later adds the circuit breaker and `list_attendees` behind the same class.
"""

import logging
from functools import lru_cache
from uuid import UUID

import httpx

from review_service.config import settings

logger = logging.getLogger(__name__)


class TicketsUnavailable(Exception):
    """Tickets could not answer (timeout, connection error, bad response): attendance unknown."""


class TicketsClient:
    def __init__(
        self,
        base_url: str | None,
        timeout: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._configured = bool(base_url)  # TICKETS_URL unset: every check is "unavailable"
        self._http = httpx.AsyncClient(
            base_url=base_url or "",
            timeout=timeout,
            transport=transport,
            headers={"X-Service-Name": "reviews"},
        )

    async def has_attended(self, event_id: UUID, user_id: UUID) -> bool:
        """True if the user has a ticket validated at the door for the event."""
        if not self._configured:
            raise TicketsUnavailable("TICKETS_URL is not set")
        try:
            response = await self._http.get(
                "/api/v1/tickets",
                params={"eventId": str(event_id), "userId": str(user_id), "status": "VALIDATED"},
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
        return bool(tickets)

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
