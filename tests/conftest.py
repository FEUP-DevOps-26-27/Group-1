"""Shared fixtures and helpers for the endpoint tests (POST now; PATCH and DELETE later)."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import Engine, create_engine, delete, select
from sqlalchemy.orm import Session

from review_service.auth import AUDIENCE, Identity, signing_keys
from review_service.clients.tickets import TicketsUnavailable, get_tickets_client
from review_service.config import settings, sqlalchemy_url
from review_service.main import app
from review_service.models import EventStatus, Review, ReviewableEvent, Target

# TestClient runs the app's lifespan. Whatever the local env files say, the tests don't consume
# real messages, don't send keep-alive requests or review invitations, and see the docs without a
# password.
settings.consumer_enabled = False
settings.invitations_enabled = False
settings.render_external_url = None
settings.docs_password = None

# A stand-in for G4's Gateway: the tests sign login tokens with their own key, and the API checks
# them against its public half instead of fetching G4's keys.
GATEWAY_URL = "https://gateway.test"
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY_ID = "test-key"
settings.gateway_url = GATEWAY_URL


class GatewayKeys:
    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK:
        public = jwt.algorithms.RSAAlgorithm.to_jwk(SIGNING_KEY.public_key(), as_dict=True)
        return jwt.PyJWK({**public, "kid": KEY_ID, "alg": "RS256"})


app.dependency_overrides[signing_keys] = GatewayKeys


class UnreachableKeys:
    """G4's keys can't be fetched (the Gateway is down)."""

    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK:
        raise jwt.PyJWKClientConnectionError("Fail to fetch data from the url")


@pytest.fixture
def unreachable_keys() -> Iterator[None]:
    app.dependency_overrides[signing_keys] = UnreachableKeys
    yield
    app.dependency_overrides[signing_keys] = GatewayKeys


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


@pytest.fixture(scope="session")
def db() -> Iterator[Engine]:
    """Sync engine for seeding and inspecting rows. The app's async engine is bound to
    TestClient's event loop, so the tests must not share it."""
    engine = create_engine(sqlalchemy_url(settings.database_url), pool_pre_ping=True)
    yield engine
    engine.dispose()


class Seed:
    """Inserts rows directly and remembers the event IDs so they can be removed afterwards."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self.event_ids: set[UUID] = set()

    def _event(self, status: EventStatus, venue_id: UUID | None) -> UUID:
        event_id = uuid4()
        self.event_ids.add(event_id)
        with Session(self._engine) as session:
            session.add(
                ReviewableEvent(
                    event_id=event_id,
                    venue_id=venue_id,
                    status=status,
                    changed_at=datetime.now(UTC),
                )
            )
            session.commit()
        return event_id

    def ended_event(self, venue_id: UUID | None = None) -> tuple[UUID, UUID]:
        venue_id = venue_id or uuid4()
        return self._event(EventStatus.ENDED, venue_id), venue_id

    def ended_event_without_venue(self) -> UUID:
        return self._event(EventStatus.ENDED, None)

    def cancelled_event(self) -> UUID:
        return self._event(EventStatus.CANCELLED, None)

    def review(
        self,
        user_id: UUID,
        event_id: UUID,
        target: Target,
        venue_id: UUID | None = None,
        *,
        rating: int = 3,
        content: str | None = None,
        created_at: datetime | None = None,
    ) -> UUID:
        """An existing review, inserted directly."""
        self.event_ids.add(event_id)
        review_id = uuid4()
        with Session(self._engine) as session:
            session.add(
                Review(
                    review_id=review_id,
                    user_id=user_id,
                    event_id=event_id,
                    target=target,
                    venue_id=venue_id,
                    rating=rating,
                    content=content,
                    created_at=created_at or datetime.now(UTC),
                )
            )
            session.commit()
        return review_id

    def cleanup(self) -> None:
        with Session(self._engine) as session:
            session.execute(delete(Review).where(Review.event_id.in_(self.event_ids)))
            session.execute(
                delete(ReviewableEvent).where(ReviewableEvent.event_id.in_(self.event_ids))
            )
            session.commit()


@pytest.fixture
def seed(db: Engine) -> Iterator[Seed]:
    seed = Seed(db)
    yield seed
    seed.cleanup()


def stored_reviews(db: Engine, event_id: UUID) -> list[Review]:
    """The reviews currently in the DB for an event."""
    with Session(db) as session:
        return list(session.scalars(select(Review).where(Review.event_id == event_id)))


class FakeTickets:
    """Same interface as `TicketsClient`. `result` is True, False, or `TicketsUnavailable`."""

    def __init__(
        self,
        result: bool | type[TicketsUnavailable] = True,
        on_call: Callable[[UUID, UUID], None] | None = None,
    ) -> None:
        self.result = result
        self.on_call = on_call
        self.calls: list[tuple[UUID, UUID]] = []

    async def has_attended(self, event_id: UUID, user: Identity) -> bool:
        self.calls.append((event_id, user.user_id))
        if self.on_call:
            self.on_call(event_id, user.user_id)
        if self.result is TicketsUnavailable:
            raise TicketsUnavailable
        return bool(self.result)


@pytest.fixture
def tickets() -> Iterator[FakeTickets]:
    """Replaces the Tickets client. Attended by default; change `tickets.result` per test."""
    fake = FakeTickets()
    app.dependency_overrides[get_tickets_client] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_tickets_client, None)


def login_token(user_id: UUID | str, roles: str = "client", **claims: Any) -> str:
    """A token like the ones G4's Users service issues. `claims` override or add claims."""
    now = datetime.now(UTC)
    payload = {
        "iss": GATEWAY_URL,
        "aud": AUDIENCE,
        "sub": str(user_id),
        "roles": roles,
        "iat": now,
        "exp": now + timedelta(hours=1),
        **claims,
    }
    return jwt.encode(payload, SIGNING_KEY, algorithm="RS256", headers={"kid": KEY_ID})


def user_headers(user_id: UUID, roles: str = "client") -> dict[str, str]:
    """A logged-in user, as the Gateway forwards them; `roles` is comma-separated."""
    return {"Authorization": f"Bearer {login_token(user_id, roles)}"}


def body(
    event_id: UUID | str,
    target: Target | str = Target.EVENT,
    rating: Any = 4,
    content: str | None = "Great event",
) -> dict[str, Any]:
    payload: dict[str, Any] = {"eventId": str(event_id), "target": str(target), "rating": rating}
    if content is not None:
        payload["content"] = content
    return payload


def assert_problem(resp: Response, status: int, code: str) -> None:
    """The response is an RFC 7807 problem in the report's §5.2.4 shape."""
    assert resp.status_code == status, resp.text
    assert resp.headers["content-type"] == "application/problem+json"
    problem = resp.json()
    assert problem["code"] == code
    assert problem["status"] == status
    for field in ("title", "detail"):
        assert isinstance(problem[field], str) and problem[field], field
