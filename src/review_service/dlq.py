"""Retries and dead-letter queue for broker messages (WP4, report §5.1.1).

The consumer hands every message it fails to process to `capture_failure`, so no message is lost
and none is redelivered forever:

* The first failure stores the message in `message_retries`; each further failure counts an
  attempt. After `max_attempts` it moves to `dead_letter_messages` (reason `MAX_RETRIES`).
* `run_retry_loop` (a task of the consumer process) runs the due retries again with exponential
  backoff, through the same handler the consumer uses.
* An admin can list the dead letters, replay one (run it through the handler now) or discard it
  (`list_dead_letters`, `replay`, `discard`, behind `api/admin.py`).

The handler is `consumer.handler.handle(body)`: it takes the raw message body, commits its own
transaction and raises on failure. It is idempotent (`processed_messages`), so running a message
again after a crash, a retry that was already applied, or a replay is harmless.

Backoff: after the n-th failed attempt the next one waits `base_delay * 2 ** (n - 1)`, i.e.
30 s, 1 min, 2 min and 4 min with the defaults. It is computed from `last_failed_at` and
`attempts`, so no extra column is needed.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from review_service.config import Settings, settings
from review_service.consumer.handler import Outcome as HandlerOutcome
from review_service.consumer.messages import InvalidMessage, parse
from review_service.errors import ApiError
from review_service.models import DeadLetterMessage, DeadLetterReason, MessageRetry

log = logging.getLogger(__name__)

Handle = Callable[[bytes], Awaitable[object]]
Sessions = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5
    base_delay: timedelta = timedelta(seconds=30)
    poll_interval: float = 10.0  # seconds between two looks at the retry table

    def delay(self, attempts: int) -> timedelta:
        """How long to wait after the `attempts`-th failed attempt."""
        return self.base_delay * 2 ** (attempts - 1)


def policy_from(config: Settings) -> RetryPolicy:
    return RetryPolicy(
        max_attempts=config.retry_max_attempts,
        base_delay=timedelta(seconds=config.retry_base_delay_s),
        poll_interval=config.retry_poll_s,
    )


DEFAULT_POLICY = policy_from(settings)  # RETRY_MAX_ATTEMPTS, RETRY_BASE_DELAY_S, RETRY_POLL_S


class Outcome(StrEnum):
    RETRYING = "RETRYING"  # kept in message_retries, will be tried again
    DEAD_LETTERED = "DEAD_LETTERED"  # gave up: moved to dead_letter_messages


class MessageRejected(Exception):
    """The handler ran but dropped the message as invalid, so it was not applied."""


def _now() -> datetime:
    return datetime.now(UTC)


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:2000]


async def process(handle: Handle, body: bytes) -> None:
    """Run one message through the handler. Raises unless it was applied (or already was)."""
    if await handle(body) == HandlerOutcome.IGNORED:
        raise MessageRejected("The handler ignored the message as invalid")


# ---- Recording failures -----------------------------------------------------------------------


async def record_failure(
    session: AsyncSession,
    *,
    message_id: UUID,
    type: str,
    payload: dict[str, Any],
    error: str,
    policy: RetryPolicy = DEFAULT_POLICY,
    now: datetime | None = None,
) -> Outcome:
    """A valid message failed. Count the attempt, or give up once `max_attempts` is reached.

    Does not commit: the caller owns the transaction.
    """
    now = now or _now()
    retry = await session.get(MessageRetry, message_id, with_for_update=True)
    if retry is None:
        retry = MessageRetry(
            message_id=message_id,
            type=type,
            payload=payload,
            attempts=1,
            last_error=error,
            first_failed_at=now,
            last_failed_at=now,
        )
        session.add(retry)
    else:
        retry.attempts += 1
        retry.last_error = error
        retry.last_failed_at = now
    await session.flush()

    if retry.attempts < policy.max_attempts:
        log.warning("Message %s failed (attempt %d): %s", message_id, retry.attempts, error)
        return Outcome.RETRYING

    session.add(
        DeadLetterMessage(
            dlq_id=uuid4(),
            message_id=message_id,
            type=type,
            payload=json.dumps(payload, default=str),
            reason=DeadLetterReason.MAX_RETRIES,
            last_error=error,
            attempts=retry.attempts,
            dead_at=now,
        )
    )
    await session.delete(retry)
    await session.flush()
    log.error("Message %s dead-lettered after %d attempts: %s", message_id, retry.attempts, error)
    return Outcome.DEAD_LETTERED


async def dead_letter_invalid(
    session: AsyncSession,
    *,
    raw: str | bytes,
    error: str,
    message_id: UUID | None = None,
    type: str | None = None,
    now: datetime | None = None,
) -> DeadLetterMessage:
    """A message we cannot handle at all, kept as received for a person to look at."""
    body = raw.decode(errors="replace") if isinstance(raw, bytes) else raw
    entry = DeadLetterMessage(
        dlq_id=uuid4(),
        message_id=message_id,
        type=type,
        payload=body,
        reason=DeadLetterReason.INVALID,
        last_error=error,
        attempts=0,
        dead_at=now or _now(),
    )
    session.add(entry)
    await session.flush()
    log.error("Invalid message dead-lettered (%s): %s", type or "unknown type", error)
    return entry


async def capture_failure(
    body: bytes,
    exc: Exception,
    sessions: Sessions,
    *,
    policy: RetryPolicy = DEFAULT_POLICY,
) -> Outcome:
    """The consumer's failure hook: store the failed message, in its own transaction.

    Raises if the database is down too. The consumer then hands the message back to the broker.
    """
    error = _describe(exc)
    try:
        message = parse(body)
        payload = json.loads(body)
    except InvalidMessage, ValueError:
        async with sessions.begin() as session:
            await dead_letter_invalid(session, raw=body, error=error)
        return Outcome.DEAD_LETTERED
    async with sessions.begin() as session:
        return await record_failure(
            session,
            message_id=message.message_id,
            type=message.type,
            payload=payload,
            error=error,
            policy=policy,
        )


# ---- Retrying ---------------------------------------------------------------------------------


def is_due(retry: MessageRetry, policy: RetryPolicy, now: datetime) -> bool:
    return retry.last_failed_at + policy.delay(retry.attempts) <= now


async def retry_due(
    sessions: Sessions,
    handle: Handle,
    *,
    policy: RetryPolicy = DEFAULT_POLICY,
    now: datetime | None = None,
    only: Collection[UUID] | None = None,
) -> int:
    """Run every retry whose backoff has elapsed. Returns how many were attempted.

    `only` restricts the run to those messages. The service never needs it; tests use it so they
    leave other people's rows in the shared dev database alone.
    """
    now = now or _now()
    async with sessions() as session:
        rows = (await session.execute(select(MessageRetry))).scalars().all()
        due = [
            retry.message_id
            for retry in rows
            if (only is None or retry.message_id in only) and is_due(retry, policy, now)
        ]
    for message_id in due:
        await _retry_one(sessions, handle, message_id, policy, now)
    return len(due)


async def _retry_one(
    sessions: Sessions, handle: Handle, message_id: UUID, policy: RetryPolicy, now: datetime
) -> None:
    """Retry one message. The handler commits its own work; then we delete the retry, or count
    the failure.

    If we crash between the two, the next run gives the handler the same message. It reports a
    duplicate, and we delete the retry then.
    """
    async with sessions.begin() as session:
        # SKIP LOCKED: if another instance is already retrying this message, leave it to them.
        retry = await session.scalar(
            select(MessageRetry)
            .where(MessageRetry.message_id == message_id)
            .with_for_update(skip_locked=True)
        )
        if retry is None or not is_due(retry, policy, now):
            return  # gone (succeeded elsewhere) or no longer due
        type_, payload = retry.type, dict(retry.payload)
        try:
            await process(handle, json.dumps(payload).encode())
        except Exception as exc:
            await record_failure(
                session,
                message_id=message_id,
                type=type_,
                payload=payload,
                error=_describe(exc),
                policy=policy,
                now=now,
            )
        else:
            await session.delete(retry)
            log.info("Message %s succeeded on retry %d", message_id, retry.attempts + 1)


async def run_retry_loop(
    sessions: Sessions, handle: Handle, policy: RetryPolicy = DEFAULT_POLICY
) -> None:
    """Retry due messages forever. Run it as a task next to the consumer."""
    while True:
        try:
            await retry_due(sessions, handle, policy=policy)
        except Exception:
            log.exception("Retry loop iteration failed")
        await asyncio.sleep(policy.poll_interval)


# ---- Admin: the dead-letter queue -------------------------------------------------------------


class Show(StrEnum):
    OPEN = "OPEN"  # not replayed or discarded yet
    RESOLVED = "RESOLVED"
    ALL = "ALL"


async def list_dead_letters(
    session: AsyncSession, show: Show = Show.OPEN
) -> Sequence[DeadLetterMessage]:
    """Newest first."""
    query = select(DeadLetterMessage).order_by(DeadLetterMessage.dead_at.desc())
    if show is Show.OPEN:
        query = query.where(DeadLetterMessage.resolved_at.is_(None))
    elif show is Show.RESOLVED:
        query = query.where(DeadLetterMessage.resolved_at.is_not(None))
    return (await session.scalars(query)).all()


async def _open_dead_letter(session: AsyncSession, dlq_id: UUID) -> DeadLetterMessage:
    """The row, locked so two admins cannot act on it at once. 404 if unknown, 409 if resolved."""
    entry = await session.get(DeadLetterMessage, dlq_id, with_for_update=True)
    if entry is None:
        raise ApiError("DEAD_LETTER_NOT_FOUND", f"No dead-letter message with id {dlq_id}")
    if entry.resolved_at is not None:
        raise ApiError("ALREADY_RESOLVED", "This message was already replayed or discarded")
    return entry


async def discard(
    session: AsyncSession, dlq_id: UUID, *, now: datetime | None = None
) -> DeadLetterMessage:
    """Give up on it for good. The row stays, with `resolved_at` set, as an audit trail."""
    entry = await _open_dead_letter(session, dlq_id)
    entry.resolved_at = now or _now()
    await session.flush()
    return entry


async def replay(
    session: AsyncSession, dlq_id: UUID, handle: Handle, *, now: datetime | None = None
) -> tuple[DeadLetterMessage, str | None]:
    """Run the message through the handler again, now.

    Returns the row and the error (None on success). On success the row is resolved; otherwise it
    stays open with one more attempt and the new error. The caller commits either way, then turns
    an error into a response.
    """
    entry = await _open_dead_letter(session, dlq_id)
    error: str | None = None
    try:
        await process(handle, entry.payload.encode())
    except MessageRejected:
        error = "The handler ignored the message as invalid, so it cannot be replayed. Discard it."
    except Exception as exc:
        error = _describe(exc)

    if error is None:
        entry.resolved_at = now or _now()
    else:
        entry.attempts += 1
        entry.last_error = error
    await session.flush()
    return entry, error
