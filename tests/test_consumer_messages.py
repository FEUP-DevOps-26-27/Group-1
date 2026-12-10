"""Unit tests of the message contract with G2 (no database, no broker)."""

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from review_service.consumer.messages import (
    EventCancelled,
    EventCompleted,
    InvalidMessage,
    parse,
)

# EventCompleted exactly as G2 sent it to us on 2026-12-10.
G2_SAMPLE = """{
  "messageId": "3f1c9a52-7d4e-4b8a-9c21-5e6f7a8b9c0d",
  "type": "EventCompleted",
  "occurredAt": "2026-12-20T23:05:00.000Z",
  "schemaVersion": 1,
  "payload": {
    "eventId": "8b2e4f10-1c3d-4e5f-a6b7-c8d9e0f1a2b3",
    "placeId": "5d6e7f80-9a1b-4c2d-8e3f-4a5b6c7d8e9f",
    "completedAt": "2026-12-20T23:05:00.000Z"
  }
}"""
COMPLETED_AT = datetime(2026, 12, 20, 23, 5, tzinfo=UTC)


def completed(**changes) -> dict:
    return json.loads(G2_SAMPLE) | changes


def completed_payload(**changes) -> dict:
    return completed()["payload"] | changes


def encode(message: dict) -> bytes:
    return json.dumps(message).encode()


def test_parses_g2s_sample() -> None:
    message = parse(G2_SAMPLE.encode())

    assert isinstance(message, EventCompleted)
    assert message.message_id == UUID("3f1c9a52-7d4e-4b8a-9c21-5e6f7a8b9c0d")
    assert message.occurred_at == COMPLETED_AT
    assert message.payload.event_id == UUID("8b2e4f10-1c3d-4e5f-a6b7-c8d9e0f1a2b3")
    assert message.payload.place_id == UUID("5d6e7f80-9a1b-4c2d-8e3f-4a5b6c7d8e9f")
    assert message.payload.completed_at == COMPLETED_AT
    assert message.payload.promoter_user_id is None  # G2 doesn't send it yet


def test_parses_promoter_user_id() -> None:
    promoter = uuid4()
    body = completed(payload=completed_payload(promoterUserId=str(promoter)))
    assert parse(encode(body)).payload.promoter_user_id == promoter


def test_parses_event_cancelled_ignoring_extra_fields() -> None:
    event_id = uuid4()
    body = completed(
        type="EventCancelled",
        payload={"eventId": str(event_id), "reason": "Rain", "reservationId": str(uuid4())},
    )
    message = parse(encode(body))

    assert isinstance(message, EventCancelled)
    assert message.payload.event_id == event_id
    assert message.occurred_at == COMPLETED_AT


def without(message: dict, key: str) -> dict:
    return {k: v for k, v in message.items() if k != key}


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"not json", id="not-json"),
        pytest.param(b"[]", id="not-an-object"),
        pytest.param(encode(completed(type="EventPublished")), id="unknown-type"),
        pytest.param(encode(without(completed(), "type")), id="no-type"),
        pytest.param(encode(completed(schemaVersion=2)), id="unknown-version"),
        pytest.param(encode(completed(messageId="42")), id="bad-message-id"),
        pytest.param(encode(without(completed(), "occurredAt")), id="no-occurred-at"),
        pytest.param(
            encode(completed(payload=without(completed_payload(), "eventId"))), id="no-event-id"
        ),
        pytest.param(
            encode(completed(payload=without(completed_payload(), "placeId"))), id="no-place-id"
        ),
        pytest.param(
            encode(completed(payload=without(completed_payload(), "completedAt"))),
            id="no-completed-at",
        ),
        pytest.param(
            encode(completed(payload=completed_payload(completedAt="2026-12-20T23:05:00.000"))),
            id="naive-datetime",
        ),
        pytest.param(
            encode(completed(payload=completed_payload(promoterUserId="nobody"))),
            id="bad-promoter-user-id",
        ),
    ],
)
def test_rejects_invalid_messages(body: bytes) -> None:
    with pytest.raises(InvalidMessage):
        parse(body)
