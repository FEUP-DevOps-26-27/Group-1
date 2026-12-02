import logging

from alembic import context
from sqlalchemy import create_engine, pool

from review_service.config import settings, sqlalchemy_url
from review_service.models import Base

logging.basicConfig(format="%(levelname)-5s [%(name)s] %(message)s")
logging.getLogger("alembic").setLevel(logging.INFO)

# Migrations use the direct (unpooled) connection, as Neon recommends for DDL.
url = sqlalchemy_url(settings.database_url_unpooled)
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """`alembic upgrade --sql`: emit SQL without connecting."""
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    with create_engine(url, poolclass=pool.NullPool).connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
