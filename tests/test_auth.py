"""`current_user` (report §5.2.1): identity from the Gateway's X-User-Id / X-User-Roles."""

from uuid import uuid4

import pytest

from review_service.auth import current_user
from review_service.errors import ApiError
from review_service.schemas import Role


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        (None, Role.USER),
        ("", Role.USER),
        ("USER", Role.USER),
        ("ADMIN", Role.ADMIN),
        ("USER,ADMIN", Role.ADMIN),
        ("USER, ADMIN", Role.ADMIN),
        ("ORGANIZER,USER", Role.USER),
        ("admin", Role.USER),
    ],
)
def test_role_is_admin_only_if_admin_is_listed(roles: str | None, expected: Role) -> None:
    user_id = uuid4()

    identity = current_user(str(user_id), roles)

    assert identity.user_id == user_id
    assert identity.role is expected


@pytest.mark.parametrize("user_id", [None, "", "not-a-uuid"])
def test_missing_or_invalid_user_id_is_unauthenticated(user_id: str | None) -> None:
    with pytest.raises(ApiError) as exc:
        current_user(user_id, "ADMIN")

    assert exc.value.code == "UNAUTHENTICATED"
    assert exc.value.status == 401
