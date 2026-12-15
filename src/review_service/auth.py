"""Who is calling: the user in the login token (report §5.2.1, §6).

G4's Gateway forwards the user's token unchanged, as `Authorization: Bearer <JWT>`, and sends no
identity headers, so every service verifies the token itself (G4's integration guide, 11 Dec):

- an RS256 signature, checked with G4's public keys from `{GATEWAY_URL}/.well-known/jwks.json`;
- `iss` is GATEWAY_URL (or JWT_ISSUER when set), `aud` is `dcn-event-platform`, and it hasn't
  expired (tokens last 1 h);
- the user is `sub` (a UUID); `roles` is comma-separated: `client`, `venue-manager`, `admin`.

Only `admin` matters to us: it lets a user delete any review and manage the dead-letter queue.
`X-User-*` headers are ignored, since anyone can send them. Reads take no token, so they keep
working when G4's keys can't be fetched (NFR1).
"""

import logging
from dataclasses import dataclass, field
from functools import cache
from typing import Annotated, Any, Protocol
from uuid import UUID

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from review_service.config import settings, token_issuer
from review_service.errors import ApiError
from review_service.schemas import Role

AUDIENCE = "dcn-event-platform"
ADMIN_ROLE = "admin"

log = logging.getLogger(__name__)
_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="LoginToken",
    bearerFormat="JWT",
    description="The access_token from G4's `POST /users/login`, through the Gateway",
)


@dataclass(frozen=True)
class Identity:
    user_id: UUID
    role: Role
    token: str = field(repr=False)  # forwarded when we call G3 for this user (clients/tickets.py)


class SigningKeys(Protocol):
    """Finds the public key that signed a token (jwt.PyJWKClient, or a fake in the tests)."""

    def get_signing_key_from_jwt(self, token: str) -> jwt.PyJWK: ...


@cache
def signing_keys() -> SigningKeys:
    """G4's public keys, fetched on first use and cached for 5 minutes."""
    if settings.gateway_url is None:
        log.error("GATEWAY_URL is not set, so no login token can be verified")
        raise ApiError("AUTH_UNAVAILABLE", "Logins can't be checked right now")
    return jwt.PyJWKClient(f"{settings.gateway_url}/.well-known/jwks.json", lifespan=300, timeout=2)


def current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    keys: Annotated[SigningKeys, Depends(signing_keys)],
) -> Identity:
    """401 UNAUTHENTICATED unless the request carries a valid login token.

    The user is ADMIN if `admin` is among the token's roles, otherwise USER (least privilege).
    """
    if credentials is None:
        raise ApiError("UNAUTHENTICATED", "Send the login token as `Authorization: Bearer <token>`")
    claims = _verify(credentials.credentials, keys)
    try:
        user_id = UUID(str(claims["sub"]))
    except ValueError:
        raise ApiError("UNAUTHENTICATED", "The token's `sub` is not a user id") from None
    roles = {role.strip() for role in str(claims.get("roles", "")).split(",")}
    role = Role.ADMIN if ADMIN_ROLE in roles else Role.USER
    return Identity(user_id=user_id, role=role, token=credentials.credentials)


def _verify(token: str, keys: SigningKeys) -> dict[str, Any]:
    try:
        key = keys.get_signing_key_from_jwt(token).key
        return jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=AUDIENCE,
            issuer=token_issuer(),
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except jwt.PyJWKClientConnectionError:
        log.exception("Could not fetch G4's signing keys")
        raise ApiError("AUTH_UNAVAILABLE", "Logins can't be checked right now") from None
    except jwt.PyJWTError as exc:
        raise ApiError("UNAUTHENTICATED", f"Invalid login token: {exc}") from None


CurrentUser = Annotated[Identity, Depends(current_user)]
