"""`current_user` (report §5.2.1, §6): the user in G4's login token, verified by the service."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import jwt
import pytest
from conftest import (
    KEY_ID,
    SIGNING_KEY,
    GatewayKeys,
    UnreachableKeys,
    assert_problem,
    login_token,
    user_headers,
)
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

from review_service.auth import current_user, signing_keys
from review_service.config import settings
from review_service.errors import ApiError
from review_service.schemas import Role


def identify(token: str, keys: Any = None) -> Any:
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    return current_user(credentials, keys or GatewayKeys())


def rejection(token: str) -> ApiError:
    with pytest.raises(ApiError) as exc:
        identify(token)
    return exc.value


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        ("client", Role.USER),
        ("venue-manager", Role.USER),
        ("", Role.USER),
        ("admin", Role.ADMIN),
        ("client,admin", Role.ADMIN),
        ("client, admin", Role.ADMIN),
        ("ADMIN", Role.USER),  # roles are lowercase; anything else gets the least privilege
    ],
)
def test_role_is_admin_only_if_admin_is_listed(roles: str, expected: Role) -> None:
    user_id = uuid4()

    identity = identify(login_token(user_id, roles))

    assert identity.user_id == user_id
    assert identity.role is expected


def claims_of(token: str) -> dict[str, Any]:
    return jwt.decode(token, options={"verify_signature": False})


def sign(claims: dict[str, Any], key: Any = SIGNING_KEY, algorithm: str = "RS256") -> str:
    return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": KEY_ID})


def test_a_token_without_roles_is_a_plain_user() -> None:
    claims = claims_of(login_token(uuid4(), "admin"))
    del claims["roles"]

    assert identify(sign(claims)).role is Role.USER


def test_no_token_is_unauthenticated() -> None:
    with pytest.raises(ApiError) as exc:
        current_user(None, GatewayKeys())

    assert exc.value.code == "UNAUTHENTICATED"
    assert exc.value.status == 401


def other_key_token() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return sign(claims_of(login_token(uuid4())), key)


def shared_secret_token() -> str:
    return sign(
        claims_of(login_token(uuid4())), "a shared secret, long enough for HS256", algorithm="HS256"
    )


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(
            login_token(uuid4(), exp=datetime.now(UTC) - timedelta(minutes=1)), id="expired"
        ),
        pytest.param(login_token(uuid4(), aud="another-platform"), id="wrong-audience"),
        pytest.param(login_token(uuid4(), iss="https://evil.example"), id="wrong-issuer"),
        pytest.param(login_token("not-a-uuid"), id="sub-not-a-uuid"),
        pytest.param(other_key_token(), id="signed-by-another-key"),
        pytest.param(shared_secret_token(), id="hs256"),
        pytest.param("not.a.jwt", id="garbage"),
    ],
)
def test_invalid_tokens_are_unauthenticated(token: str) -> None:
    error = rejection(token)

    assert error.code == "UNAUTHENTICATED"
    assert error.status == 401


@pytest.mark.parametrize("claim", ["exp", "sub", "iss", "aud"])
def test_tokens_missing_a_required_claim_are_unauthenticated(claim: str) -> None:
    claims = claims_of(login_token(uuid4()))
    del claims[claim]

    assert rejection(sign(claims)).code == "UNAUTHENTICATED"


def test_unreachable_keys_are_503_not_401() -> None:
    with pytest.raises(ApiError) as exc:
        identify(login_token(uuid4()), UnreachableKeys())

    assert exc.value.code == "AUTH_UNAVAILABLE"
    assert exc.value.status == 503


def test_reads_need_no_token_even_when_the_keys_are_unreachable(
    client: TestClient, unreachable_keys: None
) -> None:
    resp = client.get(f"/api/v1/ratings/events/{uuid4()}")

    assert resp.status_code == 200


def test_writes_answer_503_when_the_keys_are_unreachable(
    client: TestClient, unreachable_keys: None
) -> None:
    resp = client.delete(f"/api/v1/reviews/{uuid4()}", headers=user_headers(uuid4()))

    assert_problem(resp, 503, "AUTH_UNAVAILABLE")


def test_identity_headers_cannot_raise_privileges(client: TestClient) -> None:
    headers = {
        **user_headers(uuid4(), "client"),
        "X-User-Id": str(uuid4()),
        "X-User-Roles": "admin",
    }

    resp = client.get("/api/v1/admin/dead-letters", headers=headers)

    assert_problem(resp, 403, "FORBIDDEN")


def test_keys_come_from_the_gateways_jwks() -> None:
    signing_keys.cache_clear()
    try:
        keys = signing_keys()
    finally:
        signing_keys.cache_clear()

    assert isinstance(keys, jwt.PyJWKClient)
    assert keys.uri == f"{settings.gateway_url}/.well-known/jwks.json"


def test_without_a_gateway_url_logins_are_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "gateway_url", None)

    with pytest.raises(ApiError) as exc:
        signing_keys()

    assert exc.value.code == "AUTH_UNAVAILABLE"


def test_jwt_issuer_overrides_the_expected_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    """G4's local platform: keys from http://gateway:8080, tokens with iss=http://localhost:8080."""
    monkeypatch.setattr(settings, "jwt_issuer", "http://localhost:8080")
    user_id = uuid4()

    assert identify(login_token(user_id, iss="http://localhost:8080")).user_id == user_id
    assert rejection(login_token(user_id)).code == "UNAUTHENTICATED"  # iss=GATEWAY_URL no longer


def test_without_jwt_issuer_the_issuer_is_the_gateway_url() -> None:
    assert settings.jwt_issuer is None
    assert identify(login_token(uuid4(), iss=settings.gateway_url)).role is Role.USER
