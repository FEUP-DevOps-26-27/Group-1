"""#34: the API's role (`reviews_app`, migration 0005) reads and writes rows, nothing more."""

from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, ProgrammingError


@pytest.fixture
def as_app(db: Engine) -> Iterator[Connection]:
    """A connection acting as reviews_app, in a transaction that is rolled back."""
    with db.connect() as conn, conn.begin() as tx:
        try:
            conn.execute(text("SET LOCAL ROLE reviews_app"))
        except DBAPIError as exc:  # e.g. Neon, where the owner isn't allowed to SET ROLE
            pytest.skip(f"can't act as reviews_app here: {exc.orig}")
        yield conn
        tx.rollback()


def test_app_role_reads_and_writes_rows(as_app: Connection) -> None:
    as_app.execute(text("SELECT count(*) FROM reviews"))
    as_app.execute(text("DELETE FROM reviews WHERE false"))


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE reviews",
        "ALTER TABLE reviews ADD COLUMN hacked text",
        "TRUNCATE reviews",
        "CREATE TABLE hacked (id int)",
        "UPDATE alembic_version SET version_num = version_num",
    ],
)
def test_app_role_cannot_change_the_schema(as_app: Connection, statement: str) -> None:
    with pytest.raises(ProgrammingError, match="permission denied|must be owner"):
        as_app.execute(text(statement))
