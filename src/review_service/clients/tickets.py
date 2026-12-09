

from uuid import UUID

import httpx


class TicketsUnavailable(Exception):
    """Tickets could not answer (timeout, connection error, 5xx), so attendance is unknown."""


class TicketsClient:
    def __init__(
        self,
        base_url: str,
        timeout: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers={"X-Service-Name": "reviews"},
        )

    async def has_attended(self, event_id: UUID, user_id: UUID) -> bool:
        raise NotImplementedError


def get_tickets_client() -> TicketsClient:
    """FastAPI dependency; tests override it with a fake."""
    raise NotImplementedError
