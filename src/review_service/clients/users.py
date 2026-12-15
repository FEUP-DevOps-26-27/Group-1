"""Client for G4's Users service: the name and email address of an attendee we invite (WP5).

G4 has no notification service, so we email the review invitations ourselves (notifications.py)
and ask G4, who owns the users' contact details, for the address just before sending. We never
store or log it (NFR5). G4's contract (its users-service/openapi.yaml, getUserProfile):

    GET {USERS_URL}/users/{userId}
    X-Service-Key: <USERS_SERVICE_KEY>

    200 {"user_id": "<uuid>", "name": "...", "email": "...", "roles": ["client"]}
    404 {"type": "about:blank", "title": "Not Found", "status": 404, "detail": "user not found"}

USERS_URL is G4's direct URL for service-to-service lookups (G4's integration guide), not the
Gateway, which serves logged-in users. The key is secret; G4 sends it privately.

Each lookup has one deadline for the whole of it (USERS_TIMEOUT_S) and goes through a circuit
breaker (breaker.py, #28). Every failure counts towards opening it (a timeout, a connection
error, an error answer, our key refused, an answer without an address) except G4's 404 for a user
it doesn't have: that is an answer from a Users service that works.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from uuid import UUID

import httpx

from review_service.clients.breaker import CircuitBreaker, CircuitOpen, ServiceUnavailable

log = logging.getLogger(__name__)

USER_NOT_FOUND = "user not found"  # G4's `detail` for a user it doesn't have


class UsersUnavailable(ServiceUnavailable):
    """G4 didn't say who the user is (not configured, circuit open, timeout, connection error,
    error answer)."""


@dataclass(frozen=True)
class Contact:
    name: str
    email: str = field(repr=False)  # kept out of logs and tracebacks


class UsersClient:
    def __init__(
        self,
        base_url: str | None,
        service_key: str | None,
        timeout: float = 5.0,
        *,
        breaker: CircuitBreaker | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # Unset: every lookup fails, naming the setting.
        self._missing = [
            name
            for name, value in (("USERS_URL", base_url), ("USERS_SERVICE_KEY", service_key))
            if not value
        ]
        self.timeout = timeout  # seconds, for the whole lookup
        self.breaker = breaker or CircuitBreaker("G4 Users")
        self._http = httpx.AsyncClient(
            base_url=base_url or "",
            timeout=timeout,
            transport=transport,
            headers={"X-Service-Key": service_key or "", "X-Service-Name": "reviews"},
        )

    async def get_contact(self, user_id: UUID) -> Contact | None:
        """The user's name and email address, or None if G4 has no such user (the account was
        deleted). Raises `UsersUnavailable` if G4 can't say, with `attempted=False` if no request
        was sent (a setting is missing, or the circuit is open)."""
        if self._missing:
            raise UsersUnavailable(f"{' and '.join(self._missing)} not set", attempted=False)
        try:
            return await self.breaker.call(lambda: self._lookup(user_id))
        except CircuitOpen as exc:
            raise UsersUnavailable(str(exc), attempted=False) from exc

    async def _lookup(self, user_id: UUID) -> Contact | None:
        try:
            async with asyncio.timeout(self.timeout):
                response = await self._http.get(f"/users/{user_id}")
        except TimeoutError as exc:
            raise UsersUnavailable(f"Users didn't answer within {self.timeout:g} s") from exc
        except httpx.HTTPError as exc:  # timeouts, connection errors, ...
            raise UsersUnavailable(f"Users request failed: {exc!r}") from exc
        return _contact(response)

    async def aclose(self) -> None:
        await self._http.aclose()


def _contact(response: httpx.Response) -> Contact | None:
    status = response.status_code
    if status == 404 and _detail(response) == USER_NOT_FOUND:
        return None
    if status >= 500:
        log.warning("Users answered %s", status)
        raise UsersUnavailable(f"Users answered {status}")
    if not response.is_success:
        # 401/403: G4 refused our service key. Any other 404: USERS_URL isn't G4's Users service.
        log.error("Users answered %s: %s", status, _detail(response))
        raise UsersUnavailable(f"Users answered {status}")
    try:
        user = response.json()
        return Contact(name=str(user.get("name") or ""), email=str(user["email"]))
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        log.error("Users answered 200 without an email address")
        raise UsersUnavailable("Users answered without an email address") from exc


def _detail(response: httpx.Response) -> str | None:
    try:
        return response.json().get("detail")
    except ValueError, AttributeError:
        return None
