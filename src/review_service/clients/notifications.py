"""Client for G4 Notifications (report §5.3.2): email the review invitations.

G4 owns the users' contact details, so we send only the userId and G4 emails them (to Mailtrap in
development); we never store email addresses (NFR5). G4's contract is "still up to change"
(§5.3), so building the request stays in this module:

    POST /api/v1/notifications
    X-Service-Name: reviews
    Idempotency-Key: <the same on every attempt of one invitation>

    {"userId": "<uuid>", "channel": "EMAIL", "template": "REVIEW_INVITATION",
     "data": {"eventId": "<uuid>", "reviewUrl": "https://<frontend>/events/<eventId>/review"}}

    202 Accepted (any 2xx will do; the body is ignored)

Idempotency-Key isn't in the contract: G4 can use it to drop a repeat (we send an invitation again
if we crash after G4 accepted it but before we mark it sent), and ignore it otherwise.
"""

import logging
from functools import lru_cache
from uuid import UUID, uuid5

import httpx

from review_service.config import settings

logger = logging.getLogger(__name__)


class NotificationsUnavailable(Exception):
    """G4 didn't accept the notification (timeout, connection error, error answer)."""


def idempotency_key(event_id: UUID, user_id: UUID) -> str:
    """One key per invitation: the same for every attempt, different for every other one."""
    return str(uuid5(event_id, str(user_id)))


class NotificationsClient:
    def __init__(
        self,
        base_url: str | None,
        timeout: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._configured = bool(base_url)  # NOTIFICATIONS_URL unset: every call is "unavailable"
        self._http = httpx.AsyncClient(
            base_url=base_url or "",
            timeout=timeout,
            transport=transport,
            headers={"X-Service-Name": "reviews"},
        )

    async def send_review_invitation(
        self, user_id: UUID, event_id: UUID, review_url: str | None = None
    ) -> None:
        """Ask G4 to email the user an invitation to review the Event. Raises
        `NotificationsUnavailable` unless G4 accepted it."""
        if not self._configured:
            raise NotificationsUnavailable("NOTIFICATIONS_URL is not set")
        data = {"eventId": str(event_id)}
        if review_url:
            data["reviewUrl"] = review_url
        try:
            response = await self._http.post(
                "/api/v1/notifications",
                json={
                    "userId": str(user_id),
                    "channel": "EMAIL",
                    "template": "REVIEW_INVITATION",
                    "data": data,
                },
                headers={"Idempotency-Key": idempotency_key(event_id, user_id)},
            )
        except httpx.HTTPError as exc:  # timeouts, connection errors, ...
            raise NotificationsUnavailable(f"Notifications request failed: {exc!r}") from exc

        if not response.is_success:
            # 5xx is an outage. Anything else means our assumed contract is wrong; either way the
            # email wasn't accepted.
            level = logging.ERROR if response.status_code < 500 else logging.WARNING
            logger.log(level, "Notifications answered %s", response.status_code)
            raise NotificationsUnavailable(f"Notifications answered {response.status_code}")

    async def aclose(self) -> None:
        await self._http.aclose()


@lru_cache
def get_notifications_client() -> NotificationsClient:
    """Built once from the settings, for the invitation job."""
    return NotificationsClient(settings.notifications_url, settings.notifications_timeout_s)


async def close_notifications_client() -> None:
    """Close the shared client if one was created; called from the app's lifespan."""
    if get_notifications_client.cache_info().currsize:
        await get_notifications_client().aclose()
        get_notifications_client.cache_clear()
