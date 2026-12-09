"""Identity forwarded by the Gateway (report §5.2.1, §6).

The Gateway (G4) validates the JWT and forwards `X-User-Id` (the token's `sub`) and
`X-User-Roles` (plural: a comma-separated list from the token's roles claim). The names come from
G4's dcn-stack.ts, since the report doesn't name them.

`X-Service-Name` is deliberately ignored: it proves nothing (§6), so a request that carries only
that header has no user and is rejected on every route that depends on `CurrentUser`.
"""

from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header

from review_service.errors import ApiError
from review_service.schemas import Role

USER_ID_HEADER = "X-User-Id"
ROLES_HEADER = "X-User-Roles"


@dataclass(frozen=True)
class Identity:
    user_id: UUID
    role: Role


def current_user(
    user_id: Annotated[str | None, Header(alias=USER_ID_HEADER)] = None,
    roles: Annotated[str | None, Header(alias=ROLES_HEADER)] = None,
) -> Identity:
    """401 UNAUTHENTICATED unless the Gateway forwarded a valid user id.

    The user is ADMIN if ADMIN is in the roles list, otherwise USER (least privilege). Missing
    headers and role names we don't use are ignored.
    """
    if user_id is None:
        raise ApiError("UNAUTHENTICATED", "No authenticated user")
    try:
        parsed_id = UUID(user_id)
    except ValueError:
        raise ApiError("UNAUTHENTICATED", f"{USER_ID_HEADER} is not a valid user id") from None
    names = {name.strip() for name in (roles or "").split(",")}
    return Identity(user_id=parsed_id, role=Role.ADMIN if Role.ADMIN in names else Role.USER)


CurrentUser = Annotated[Identity, Depends(current_user)]
