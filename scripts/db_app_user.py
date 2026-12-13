"""Create or update the API's login role, a member of `reviews_app` (migration 0005).

    APP_DB_USER=reviews_api APP_DB_PASSWORD=... python scripts/db_app_user.py

Runs as the database owner (DATABASE_URL_UNPOOLED), after `alembic upgrade head`. compose.yaml's
`migrate` service runs it, so the API container connects with least privilege. Safe to repeat: an
existing role only gets its password and membership set again. On Neon, make the role in the console
instead (see the README).
"""

import os
import sys

import psycopg
from psycopg import sql
from sqlalchemy import make_url

from review_service.config import settings

GROUP_ROLE = "reviews_app"


def main() -> int:
    user, password = os.environ.get("APP_DB_USER"), os.environ.get("APP_DB_PASSWORD")
    if not user or not password:
        sys.exit("Set APP_DB_USER and APP_DB_PASSWORD.")
    url = make_url(settings.database_url_unpooled).set(drivername="postgresql")
    with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [user]).fetchone()
        verb = sql.SQL("ALTER" if exists else "CREATE")
        conn.execute(
            sql.SQL("{} ROLE {} LOGIN PASSWORD {}").format(
                verb, sql.Identifier(user), sql.Literal(password)
            )
        )
        conn.execute(
            sql.SQL("GRANT {} TO {}").format(sql.Identifier(GROUP_ROLE), sql.Identifier(user))
        )
    print(f"{'Updated' if exists else 'Created'} login role {user!r}, member of {GROUP_ROLE!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
