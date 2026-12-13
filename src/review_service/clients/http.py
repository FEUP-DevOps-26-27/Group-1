"""What the clients of other services share: a timeout and a circuit breaker (WP5).

* Timeout. Every request has a deadline for the whole of it, not only for each read, so a slow
  service can't hold up POST /reviews or the invitation job for long.
* Circuit breaker (breaker.py). Timeouts, connection errors and 5xx answers count as failures.
  After a few in a row the client stops calling the service for a while and fails at once.

Every error becomes the client's own `unavailable` exception, so callers handle one exception per
service. Its `attempted` is False when no request was sent (the service's URL isn't set, or the
circuit is open): the invitation job counts only attempts that reached the service.
"""

import asyncio
import logging
from typing import Any, ClassVar

import httpx

from review_service.clients.breaker import CircuitBreaker, CircuitOpen
from review_service.config import settings

log = logging.getLogger(__name__)


class ServiceUnavailable(Exception):
    """The service didn't give a usable answer."""

    def __init__(self, message: str = "", *, attempted: bool = True) -> None:
        super().__init__(message)
        self.attempted = attempted  # False: no request was sent (URL not set, or circuit open)


class ServiceClient:
    """Base of the clients. Subclasses set `service`, `url_setting` and `unavailable`."""

    service: ClassVar[str]  # for logs and errors, e.g. "Tickets"
    url_setting: ClassVar[str]  # the variable that holds the base URL, e.g. "TICKETS_URL"
    unavailable: ClassVar[type[ServiceUnavailable]] = ServiceUnavailable

    def __init__(
        self,
        base_url: str | None,
        timeout: float = 2.0,
        *,
        breaker: CircuitBreaker | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._configured = bool(base_url)  # URL unset: every call is "unavailable"
        self._timeout = timeout  # each request passes it (or its own) to httpx: see _send
        self.breaker = breaker or CircuitBreaker(
            self.service,
            failure_threshold=settings.circuit_failure_threshold,
            reset_timeout=settings.circuit_reset_s,
        )
        self._http = httpx.AsyncClient(
            base_url=base_url or "", transport=transport, headers={"X-Service-Name": "reviews"}
        )

    async def _request(
        self, method: str, path: str, *, timeout: float | None = None, **kwargs: Any
    ) -> httpx.Response:
        """Send one request through the breaker. Returns only a 2xx answer; raises otherwise.

        `timeout` replaces the client's own for this request, for a call slower than the rest.
        """
        if not self._configured:
            raise self.unavailable(f"{self.url_setting} is not set", attempted=False)
        deadline = timeout or self._timeout
        try:
            response = await self.breaker.call(lambda: self._send(method, path, deadline, **kwargs))
        except CircuitOpen as exc:
            raise self.unavailable(str(exc), attempted=False) from exc
        if not response.is_success:
            # Not counted by the breaker: the service is up, but our request doesn't match its
            # contract (a 4xx), or the answer is one we don't expect (e.g. a redirect).
            log.error("%s answered %s to %s %s", self.service, response.status_code, method, path)
            raise self.unavailable(f"{self.service} answered {response.status_code}")
        return response

    async def _send(self, method: str, path: str, deadline: float, **kwargs: Any) -> httpx.Response:
        """The request itself, which the breaker watches: every exception here is a failure."""
        try:
            # httpx's own timeout applies to each step (connect, each read, ...); this one bounds
            # the whole request, so a service that answers a byte at a time can't hold us either.
            async with asyncio.timeout(deadline):
                response = await self._http.request(method, path, timeout=deadline, **kwargs)
        except (httpx.HTTPError, TimeoutError) as exc:
            raise self.unavailable(f"{self.service} request failed: {exc!r}") from exc
        if response.status_code >= 500:
            log.warning("%s answered %s to %s %s", self.service, response.status_code, method, path)
            raise self.unavailable(f"{self.service} answered {response.status_code}")
        return response

    async def aclose(self) -> None:
        await self._http.aclose()
