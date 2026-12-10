"""The admin endpoints of the dead-letter queue: ADMIN only, list, replay and discard."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from conftest import assert_problem, user_headers
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session

from review_service.api.admin import get_handle
from review_service.consumer.handler import Outcome as HandlerOutcome
from review_service.main import app
from review_service.models import (
    DeadLetterMessage,
    DeadLetterReason,
    DeadLetterResolution,
    EventStatus,
    ProcessedMessage,
    ReviewableEvent,
)

BASE = "/api/v1/admin/dead-letters"
ENDPOINTS = [("GET", ""), ("POST", "/{}/replay"), ("POST", "/{}/discard")]
ADMIN_ID = uuid4()
ADMIN = user_headers(ADMIN_ID, "ADMIN")
USER = user_headers(uuid4(), "USER")
NOW = datetime.now(UTC)


def completed(message_id: UUID, event_id: UUID) -> str:
    """An EventCompleted message as G2 sends it."""
    return json.dumps(
        {
            "messageId": str(message_id),
            "type": "EventCompleted",
            "occurredAt": "2026-12-10T11:59:00Z",
            "schemaVersion": 1,
            "payload": {
                "eventId": str(event_id),
                "placeId": str(uuid4()),
                "completedAt": "2026-12-10T11:58:00Z",
            },
        }
    )


class Rows:
    """Dead-letter rows inserted directly; removed afterwards. The dev database is shared, so a
    test only ever looks at (and deletes) its own rows."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self.dlq_ids: set[UUID] = set()
        self.message_ids: set[UUID] = set()
        self.event_ids: set[UUID] = set()

    def add(
        self,
        *,
        payload: str | None = None,
        resolved: bool = False,
        dead_at: datetime = NOW,
        reason: DeadLetterReason = DeadLetterReason.MAX_RETRIES,
    ) -> tuple[UUID, UUID, UUID]:
        """Returns (dlq_id, message_id, event_id)."""
        dlq_id, message_id, event_id = uuid4(), uuid4(), uuid4()
        self.dlq_ids.add(dlq_id)
        self.message_ids.add(message_id)
        self.event_ids.add(event_id)
        with Session(self._engine) as session:
            session.add(
                DeadLetterMessage(
                    dlq_id=dlq_id,
                    message_id=message_id,
                    type="EventCompleted",
                    payload=payload or completed(message_id, event_id),
                    reason=reason,
                    last_error="boom",
                    attempts=5,
                    dead_at=dead_at,
                    resolved_at=NOW if resolved else None,
                )
            )
            session.commit()
        return dlq_id, message_id, event_id

    def get(self, dlq_id: UUID) -> DeadLetterMessage:
        with Session(self._engine) as session:
            row = session.get(DeadLetterMessage, dlq_id)
            assert row is not None
            return row

    def event(self, event_id: UUID) -> ReviewableEvent | None:
        with Session(self._engine) as session:
            return session.get(ReviewableEvent, event_id)

    def cleanup(self) -> None:
        with Session(self._engine) as session:
            session.execute(
                delete(DeadLetterMessage).where(DeadLetterMessage.dlq_id.in_(self.dlq_ids))
            )
            session.execute(
                delete(ProcessedMessage).where(ProcessedMessage.message_id.in_(self.message_ids))
            )
            session.execute(
                delete(ReviewableEvent).where(ReviewableEvent.event_id.in_(self.event_ids))
            )
            session.commit()


@pytest.fixture
def rows(db: Engine) -> Iterator[Rows]:
    rows = Rows(db)
    yield rows
    rows.cleanup()


class FakeHandle:
    """A stand-in for the consumer's handler. Records the messages it was given."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.result: object = HandlerOutcome.PROCESSED
        self.error: Exception | None = None

    async def __call__(self, body: bytes) -> object:
        try:
            self.messages.append(json.loads(body))
        except ValueError:
            self.messages.append({"raw": body.decode()})
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def handle() -> Iterator[FakeHandle]:
    fake = FakeHandle()
    app.dependency_overrides[get_handle] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_handle, None)


def listed(client: TestClient, ids: set[UUID], **params: str) -> list[dict[str, Any]]:
    """The listed entries that belong to this test, in the order the API returned them."""
    resp = client.get(BASE, params=params, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    return [entry for entry in resp.json() if UUID(entry["dlqId"]) in ids]


# ---- Who may call -----------------------------------------------------------------------------


@pytest.mark.parametrize("method, suffix", ENDPOINTS)
def test_needs_an_authenticated_user(client: TestClient, method: str, suffix: str) -> None:
    resp = client.request(method, BASE + suffix.format(uuid4()))

    assert_problem(resp, 401, "UNAUTHENTICATED")


@pytest.mark.parametrize("method, suffix", ENDPOINTS)
def test_a_regular_user_is_forbidden(
    client: TestClient, rows: Rows, method: str, suffix: str
) -> None:
    dlq_id, _, _ = rows.add()

    resp = client.request(method, BASE + suffix.format(dlq_id), headers=USER)

    assert_problem(resp, 403, "FORBIDDEN")
    assert rows.get(dlq_id).resolved_at is None


def test_x_service_name_grants_nothing(client: TestClient) -> None:
    resp = client.get(BASE, headers={"X-Service-Name": "places"})

    assert_problem(resp, 401, "UNAUTHENTICATED")


# ---- Listing ----------------------------------------------------------------------------------


def test_lists_open_messages_newest_first(client: TestClient, rows: Rows) -> None:
    old, _, _ = rows.add(dead_at=NOW - timedelta(hours=2))
    new, _, _ = rows.add(dead_at=NOW - timedelta(hours=1))
    done, _, _ = rows.add(resolved=True)

    entries = listed(client, {old, new, done})

    assert [UUID(e["dlqId"]) for e in entries] == [new, old]


def test_entry_has_the_documented_shape(client: TestClient, rows: Rows) -> None:
    dlq_id, message_id, _ = rows.add()

    [entry] = listed(client, {dlq_id})

    assert entry["messageId"] == str(message_id)
    assert entry["type"] == "EventCompleted"
    assert entry["reason"] == "MAX_RETRIES"
    assert entry["lastError"] == "boom"
    assert entry["attempts"] == 5
    assert entry["resolvedAt"] is entry["resolution"] is entry["resolvedBy"] is None
    assert isinstance(entry["payload"], str)
    assert set(entry) == {
        "dlqId", "messageId", "type", "payload", "reason", "lastError",
        "attempts", "deadAt", "resolvedAt", "resolution", "resolvedBy",
    }  # fmt: skip


def test_status_filter(client: TestClient, rows: Rows) -> None:
    open_, _, _ = rows.add()
    done, _, _ = rows.add(resolved=True)
    ids = {open_, done}

    assert {UUID(e["dlqId"]) for e in listed(client, ids, status="OPEN")} == {open_}
    assert {UUID(e["dlqId"]) for e in listed(client, ids, status="RESOLVED")} == {done}
    assert {UUID(e["dlqId"]) for e in listed(client, ids, status="ALL")} == ids


def test_the_list_is_paged(client: TestClient, rows: Rows) -> None:
    ids = [rows.add(dead_at=NOW - timedelta(minutes=n))[0] for n in range(3)]  # newest first

    def page(**params: str) -> list[UUID]:
        resp = client.get(BASE, params={"status": "ALL", **params}, headers=ADMIN)
        assert resp.status_code == 200, resp.text
        return [UUID(e["dlqId"]) for e in resp.json()]

    assert len(page(limit="1")) == 1
    assert page(limit="2") == page()[:2]
    # The other rows in the shared database come before or after ours, so look for ours by offset.
    everything = page(limit="500")
    start = everything.index(ids[0])
    assert page(limit="2", offset=str(start)) == ids[:2]
    assert page(limit="2", offset=str(start + 2))[:1] == ids[2:]


@pytest.mark.parametrize("params", [{"limit": "0"}, {"limit": "501"}, {"offset": "-1"}])
def test_a_bad_page_is_rejected(client: TestClient, params: dict[str, str]) -> None:
    resp = client.get(BASE, params=params, headers=ADMIN)

    assert resp.status_code in (400, 422)


def test_unknown_status_is_rejected(client: TestClient) -> None:
    resp = client.get(BASE, params={"status": "SOMETIMES"}, headers=ADMIN)

    assert resp.status_code in (400, 422)  # 400 VALIDATION_ERROR once the shared handler is in


# ---- Replaying --------------------------------------------------------------------------------


def test_replay_runs_the_handler_and_resolves_the_message(
    client: TestClient, rows: Rows, handle: FakeHandle
) -> None:
    dlq_id, message_id, _ = rows.add()

    resp = client.post(f"{BASE}/{dlq_id}/replay", headers=ADMIN)

    assert resp.status_code == 200, resp.text
    assert resp.json()["resolvedAt"] is not None
    assert [m["messageId"] for m in handle.messages] == [str(message_id)]
    row = rows.get(dlq_id)
    assert row.resolved_at is not None
    assert row.resolution is DeadLetterResolution.REPLAYED
    assert row.resolved_by == ADMIN_ID  # who did it
    assert resp.json()["resolution"] == "REPLAYED"
    assert resp.json()["resolvedBy"] == str(ADMIN_ID)


def test_replay_applies_the_message_with_the_real_handler(client: TestClient, rows: Rows) -> None:
    dlq_id, _, event_id = rows.add()  # no `handle` fixture: the consumer's own handler runs

    resp = client.post(f"{BASE}/{dlq_id}/replay", headers=ADMIN)

    assert resp.status_code == 200, resp.text
    event = rows.event(event_id)
    assert event is not None
    assert event.status is EventStatus.ENDED
    assert rows.get(dlq_id).resolved_at is not None


def test_failed_replay_stays_open_with_the_new_error(
    client: TestClient, rows: Rows, handle: FakeHandle
) -> None:
    dlq_id, _, _ = rows.add()
    handle.error = ValueError("still broken")

    resp = client.post(f"{BASE}/{dlq_id}/replay", headers=ADMIN)

    assert_problem(resp, 502, "REPLAY_FAILED")
    assert "still broken" in resp.json()["detail"]
    row = rows.get(dlq_id)
    assert row.resolved_at is None
    assert row.attempts == 6
    assert row.last_error == "ValueError: still broken"


def test_a_message_the_handler_ignores_cannot_be_replayed(
    client: TestClient, rows: Rows, handle: FakeHandle
) -> None:
    dlq_id, _, _ = rows.add(payload='{"messageId": "not closed', reason=DeadLetterReason.INVALID)
    handle.result = HandlerOutcome.IGNORED

    resp = client.post(f"{BASE}/{dlq_id}/replay", headers=ADMIN)

    assert_problem(resp, 502, "REPLAY_FAILED")
    assert "Discard" in resp.json()["detail"]
    assert rows.get(dlq_id).resolved_at is None


def test_replay_twice_is_409(client: TestClient, rows: Rows, handle: FakeHandle) -> None:
    dlq_id, _, _ = rows.add()
    client.post(f"{BASE}/{dlq_id}/replay", headers=ADMIN)

    resp = client.post(f"{BASE}/{dlq_id}/replay", headers=ADMIN)

    assert_problem(resp, 409, "ALREADY_RESOLVED")
    assert len(handle.messages) == 1


def test_replay_unknown_message_is_404(client: TestClient, handle: FakeHandle) -> None:
    resp = client.post(f"{BASE}/{uuid4()}/replay", headers=ADMIN)

    assert_problem(resp, 404, "DEAD_LETTER_NOT_FOUND")


def test_replay_bad_id_is_rejected(client: TestClient) -> None:
    resp = client.post(f"{BASE}/not-a-uuid/replay", headers=ADMIN)

    assert resp.status_code in (400, 422)  # 400 VALIDATION_ERROR once the shared handler is in


# ---- Discarding -------------------------------------------------------------------------------


def test_discard_resolves_without_running_the_handler(
    client: TestClient, rows: Rows, handle: FakeHandle
) -> None:
    dlq_id, _, _ = rows.add()

    resp = client.post(f"{BASE}/{dlq_id}/discard", headers=ADMIN)

    assert resp.status_code == 200, resp.text
    assert resp.json()["resolvedAt"] is not None
    row = rows.get(dlq_id)
    assert row.resolved_at is not None
    assert row.resolution is DeadLetterResolution.DISCARDED
    assert row.resolved_by == ADMIN_ID
    assert resp.json()["resolution"] == "DISCARDED"
    assert handle.messages == []
    assert listed(client, {dlq_id}) == []  # gone from the open list
    assert len(listed(client, {dlq_id}, status="RESOLVED")) == 1  # but kept, as an audit trail


def test_discard_twice_is_409(client: TestClient, rows: Rows) -> None:
    dlq_id, _, _ = rows.add()
    client.post(f"{BASE}/{dlq_id}/discard", headers=ADMIN)

    resp = client.post(f"{BASE}/{dlq_id}/discard", headers=ADMIN)

    assert_problem(resp, 409, "ALREADY_RESOLVED")


def test_a_replayed_message_cannot_then_be_discarded(
    client: TestClient, rows: Rows, handle: FakeHandle
) -> None:
    dlq_id, _, _ = rows.add()
    client.post(f"{BASE}/{dlq_id}/replay", headers=ADMIN)

    resp = client.post(f"{BASE}/{dlq_id}/discard", headers=ADMIN)

    assert_problem(resp, 409, "ALREADY_RESOLVED")


def test_discard_unknown_message_is_404(client: TestClient) -> None:
    resp = client.post(f"{BASE}/{uuid4()}/discard", headers=ADMIN)

    assert_problem(resp, 404, "DEAD_LETTER_NOT_FOUND")
