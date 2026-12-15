"""A circuit breaker for the services the review invitations call (WP5, #28): G4's Users service
and Mailtrap.

When one of them is down or too slow, every invitation would wait for its deadline before failing
and use up one of its attempts (invitations.py). After `failure_threshold` failures in a row the
circuit *opens*: calls fail at once, without touching the network, and the invitation job stops
its run without counting an attempt. After `open_for` seconds it is *half-open*: one trial call
goes through. If it works the circuit closes; if it fails the circuit opens for another
`open_for` seconds.

    CLOSED ──failure_threshold failures in a row──▶ OPEN ──open_for seconds──▶ HALF_OPEN
      ▲                                               ▲                          │
      └─────────────────trial call worked─────────────┼──────────────────────────┤
                                                      └─────trial call failed────┘

A failure is any exception the protected call raises, except the ones passed as `not_failures`:
answers about one request from a service that works (Mailtrap refusing one email). The clients
decide what counts: users.py and email.py.

Each client has its own breaker, in memory, so each instance of the service has its own. Its state
is on /metrics: `circuit_breaker_state{dependency="g4_users"}` (0 closed, 1 open, 2 half-open).
"""

import logging
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum

from prometheus_client import Gauge

log = logging.getLogger(__name__)


class State(StrEnum):
    CLOSED = "CLOSED"  # calls go through
    OPEN = "OPEN"  # calls fail at once
    HALF_OPEN = "HALF_OPEN"  # one trial call goes through


STATE = Gauge(
    "circuit_breaker_state",
    "State of the circuit breaker in front of a dependency: 0 closed, 1 open, 2 half-open",
    ["dependency"],
)
_STATE_VALUE = {State.CLOSED: 0, State.OPEN: 1, State.HALF_OPEN: 2}


class CircuitOpen(Exception):
    """Raised instead of making the call, while the circuit is open."""


class ServiceUnavailable(Exception):
    """A service didn't do what we asked. Each client raises its own subclass.

    `attempted` is False when no request was sent (a setting is missing, or the circuit is open):
    the invitation job counts only attempts that reached the service.
    """

    def __init__(self, message: str = "", *, attempted: bool = True) -> None:
        super().__init__(message)
        self.attempted = attempted


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 3,
        open_for: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be at least 1")
        self.name = name  # for the logs, e.g. "G4 Users"
        self.failure_threshold = failure_threshold
        self.open_for = open_for  # seconds
        self._clock = clock
        self._failures = 0  # in a row, while closed
        self._opened_at: float | None = None  # None while closed
        self._trial_running = False
        STATE.labels(name.lower().replace(" ", "_")).set_function(lambda: _STATE_VALUE[self.state])

    @property
    def state(self) -> State:
        if self._opened_at is None:
            return State.CLOSED
        if self._clock() - self._opened_at < self.open_for:
            return State.OPEN
        return State.HALF_OPEN

    def rejects(self) -> bool:
        """Whether a call made now would fail at once with `CircuitOpen`."""
        state = self.state
        return state is State.OPEN or (state is State.HALF_OPEN and self._trial_running)

    async def call[T](
        self,
        func: Callable[[], Awaitable[T]],
        *,
        not_failures: tuple[type[Exception], ...] = (),
    ) -> T:
        """`await func()`, or raise `CircuitOpen` without calling it while the circuit is open."""
        trial = self._admit()
        try:
            result = await func()
        except not_failures:
            self._succeeded(trial)  # the service answered: it works
            raise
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
                log.info("%s circuit half-open: trying one call", self.name)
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
            "%s circuit opened (%s): calls fail at once for %g s",
            self.name,
            why,
            self.open_for,
        )
