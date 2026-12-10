"""Admin endpoints for the dead-letter queue: list, replay and discard failed broker messages.

ADMIN only. The Gateway (G4) routes only `/api/v1/reviews*` and `/api/v1/ratings*` to us, so these
are reached directly (operations, demos), with `X-User-Id` and `X-User-Roles: ADMIN`.

Like every endpoint here, they trust the identity headers, which only the Gateway can set because
the service is reachable only through it (report §6). That is a property of the deployment (G4).
"""

from datetime import datetime
from functools import partial
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query

from review_service import dlq
from review_service.auth import CurrentUser, Identity
from review_service.consumer import handler
from review_service.db import SessionDep, SessionLocal
from review_service.errors import ApiError
from review_service.models import DeadLetterReason, DeadLetterResolution
from review_service.schemas import CamelModel, Role, problems


def require_admin(user: CurrentUser) -> Identity:
    if user.role is not Role.ADMIN:
        raise ApiError("FORBIDDEN", "Only administrators can manage the dead-letter queue")
    return user


def get_handle() -> dlq.Handle:
    """What replay runs: the consumer's own message handler."""
    return partial(handler.handle, sessionmaker=SessionLocal)


HandleDep = Annotated[dlq.Handle, Depends(get_handle)]
Admin = Annotated[Identity, Depends(require_admin)]  # the caller, once known to be an ADMIN

router = APIRouter(
    prefix="/api/v1/admin/dead-letters",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)

DeadLetterId = Annotated[UUID, Path(alias="dlqId")]
AUTH_ERRORS = ("VALIDATION_ERROR", "UNAUTHENTICATED", "FORBIDDEN")
MAX_LIMIT = 500


class DeadLetter(CamelModel):
    dlq_id: UUID
    message_id: UUID | None
    type: str | None
    payload: str  # the raw body as received, even if it is not valid JSON
    reason: DeadLetterReason
    last_error: str | None
    attempts: int
    dead_at: datetime
    resolved_at: datetime | None
    resolution: DeadLetterResolution | None  # REPLAYED or DISCARDED, once resolved
    resolved_by: UUID | None  # the admin who did it


@router.get("", responses=problems(*AUTH_ERRORS))
async def list_dead_letters(
    session: SessionDep,
    show: Annotated[
        dlq.Show,
        Query(alias="status", description="`OPEN` (default), `RESOLVED` or `ALL`"),
    ] = dlq.Show.OPEN,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT, description="Page size")] = 100,
    offset: Annotated[int, Query(ge=0, description="Messages to skip")] = 0,
) -> list[DeadLetter]:
    """Messages we gave up on, newest first, one page at a time. By default only those nobody
    has handled yet."""
    entries = await dlq.list_dead_letters(session, show, limit=limit, offset=offset)
    return [DeadLetter.model_validate(e) for e in entries]


@router.post(
    "/{dlqId}/replay",
    responses=problems(*AUTH_ERRORS, "DEAD_LETTER_NOT_FOUND", "ALREADY_RESOLVED", "REPLAY_FAILED"),
)
async def replay_dead_letter(
    dlq_id: DeadLetterId, session: SessionDep, handle: HandleDep, admin: Admin
) -> DeadLetter:
    """Process the message again, now. On success it is marked resolved.

    If it fails again it stays open, with one more attempt and the new error, and the response is
    `502 REPLAY_FAILED`.
    """
    entry, error = await dlq.replay(session, dlq_id, handle, by=admin.user_id)
    await session.commit()  # also keeps the failed attempt on the row
    if error is not None:
        raise ApiError("REPLAY_FAILED", error)
    return DeadLetter.model_validate(entry)


@router.post(
    "/{dlqId}/discard",
    responses=problems(*AUTH_ERRORS, "DEAD_LETTER_NOT_FOUND", "ALREADY_RESOLVED"),
)
async def discard_dead_letter(
    dlq_id: DeadLetterId, session: SessionDep, admin: Admin
) -> DeadLetter:
    """Give up on the message for good. It stays in the list as resolved, as an audit trail."""
    entry = await dlq.discard(session, dlq_id, by=admin.user_id)
    await session.commit()
    return DeadLetter.model_validate(entry)
