"""A circuit breaker for the services we call (WP5).

When Tickets (G3) or Notifications (G4) is down, every call to it would wait for its timeout before
failing. After `failure_threshold` failures in a row the circuit *opens*: calls fail at once,
without touching the network, so POST /reviews answers 503 straight away and the invitation job
stops its run instead of waiting on every invitation. After `reset_timeout` seconds the circuit is
*half-open*: one trial call goes through. If it works the circuit closes; if it fails the circuit
stays open for another `reset_timeout`.

    CLOSED ──failure_threshold failures in a row──▶ OPEN ──reset_timeout──▶ HALF_OPEN
      ▲                                               ▲                        │
      └───────────────trial call worked───────────────┼────────────────────────┤
                                                      └───trial call failed────┘

A failure is any exception the protected call raises. The clients protect only the request itself,
so timeouts, connection errors and 5xx answers count, and a 4xx doesn't: the service is up
(clients/http.py).

Each client has its own breaker, shared by everything that uses that client (the API and the
invitation job). It lives in memory, so each instance of the service has its own.
"""

import logging
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum

log = logging.getLogger(__name__)


class State(StrEnum):
    CLOSED = "CLOSED"  # calls go through
    OPEN = "OPEN"  # calls fail at once
    HALF_OPEN = "HALF_OPEN"  # one trial call goes through


class CircuitOpen(Exception):
    """Raised instead of making the call, while the circuit is open."""


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        reset_timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout  # seconds
        self._clock = clock
        self._failures = 0  # in a row, while closed
        self._opened_at: float | None = None  # None while closed
        self._trial_running = False

    @property
    def state(self) -> State:
        if self._opened_at is None:
            return State.CLOSED
        if self._clock() - self._opened_at < self.reset_timeout:
            return State.OPEN
        return State.HALF_OPEN

    async def call[T](self, func: Callable[[], Awaitable[T]]) -> T:
        """`await func()`, or raise `CircuitOpen` without calling it while the circuit is open."""
        trial = self._admit()
        try:
            result = await func()
        except Exception:
            self._failed(trial)
            raise
        except BaseException:
            # Cancelled: that says nothing about the service, so let the next call be the trial.
            if trial:
                self._trial_running = False
            raise
        self._succeeded(trial)
        return result

    def _admit(self) -> bool:
        """Raise if the call may not go through; True if it is the half-open trial."""
        match self.state:
            case State.CLOSED:
                return False
            case State.HALF_OPEN if not self._trial_running:
                self._trial_running = True
                return True
        raise CircuitOpen(f"{self.name} circuit is open: not calling it for now")

    def _failed(self, trial: bool) -> None:
        if trial:
            self._trial_running = False
            self._open("the trial call failed")
        elif self._opened_at is None:
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._open(f"{self._failures} failures in a row")
        # Otherwise the call went through before the circuit opened: it's open already.

    def _succeeded(self, trial: bool) -> None:
        if trial:
            self._trial_running = False
            self._opened_at = None
            self._failures = 0
            log.info("%s circuit closed: the trial call worked", self.name)
        elif self._opened_at is None:
            self._failures = 0
        # Otherwise the call went through before the circuit opened. Only the trial closes it.

    def _open(self, why: str) -> None:
        self._opened_at = self._clock()
        log.warning(
            "%s circuit opened (%s): calls fail at once for %.0f s",
            self.name,
            why,
            self.reset_timeout,
        )
