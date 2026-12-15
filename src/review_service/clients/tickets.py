"""Client for G3's Ticketing: did this user attend this Event? (report §5.3.1)

G3 has no endpoint for other services to ask about any user, so we ask as the user: through G4's
Gateway, which routes `/tickets/*` to G3, with the user's own login token,
`GET /tickets/me?eventId=<id>` lists their tickets for the Event. A ticket that is VALID, or that G3
marked EXPIRED when the Event completed, was held until the end: the user attended, as far as
anyone can tell (G3 doesn't check tickets at the door). RETURNED and CANCELLED tickets don't count.
"""

import logging
from functools import lru_cache
from uuid import UUID

import httpx

from review_service.auth import Identity
from review_service.config import settings

logger = logging.getLogger(__name__)

HELD_TO_THE_END = {"VALID", "EXPIRED"}
PAGE_SIZE = 100  # G3's maximum; one user holds far fewer tickets for one Event


class TicketsUnavailable(Exception):
    """Tickets could not answer (timeout, connection error, bad response): attendance unknown."""


class TicketsClient:
    def __init__(
        self,
        base_url: str | None,
        timeout: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._configured = bool(base_url)  # no URL: every check is "unavailable"
        self._http = httpx.AsyncClient(
            base_url=base_url or "", timeout=timeout, transport=transport
        )

    async def has_attended(self, event_id: UUID, user: Identity) -> bool:
        """True if the user held a ticket for the Event until it ended."""
        if not self._configured:
            raise TicketsUnavailable("Neither TICKETS_URL nor GATEWAY_URL is set")
        try:
            response = await self._http.get(
                "/tickets/me",
                params={"eventId": str(event_id), "pageSize": PAGE_SIZE},
                headers={"Authorization": f"Bearer {user.token}"},
            )
        except httpx.HTTPError as exc:  # timeouts, connection errors, ...
            raise TicketsUnavailable(f"Tickets request failed: {exc!r}") from exc

        if response.status_code >= 400:
            # 5xx is an outage. A 4xx means the Gateway or G3 refused a token we accepted, or the
            # contract changed; either way we can't verify attendance, so don't guess.
            level = logging.ERROR if response.status_code < 500 else logging.WARNING
            logger.log(level, "Tickets answered %s", response.status_code)
            raise TicketsUnavailable(f"Tickets answered {response.status_code}")

        try:
            tickets = response.json()["items"]
            return any(ticket["status"] in HELD_TO_THE_END for ticket in tickets)
        except (ValueError, KeyError, TypeError) as exc:
            raise TicketsUnavailable("Tickets answered with an unexpected body") from exc

    async def aclose(self) -> None:
        await self._http.aclose()


@lru_cache
def get_tickets_client() -> TicketsClient:
    """FastAPI dependency, built once from the settings. Tests override it with a fake."""
    base_url = settings.tickets_url or settings.gateway_url
    if not base_url:
        logger.error(
            "No TICKETS_URL or GATEWAY_URL: attendance can't be checked, POST /reviews 503s"
        )
    return TicketsClient(base_url, settings.tickets_timeout_s)


async def close_tickets_client() -> None:
    """Close the shared client if one was created; called from the app's lifespan."""
    if get_tickets_client.cache_info().currsize:
        await get_tickets_client().aclose()
        get_tickets_client.cache_clear()
