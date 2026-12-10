from pydantic_settings import BaseSettings
from sqlalchemy import URL, make_url


class Settings(BaseSettings):
    """Read from the environment. `make` loads config/<ENV>.env (committed, no secrets) and, for
    dev and prod, the Neon credentials in .env.dev / .env.prod (pulled by `make setup`)."""

    database_url: str  # pooled connection, used by the app
    database_url_unpooled: str  # direct connection, used by migrations

    # G3 Tickets (report §5.3.1). Unset: creating a review answers 503 TICKETS_UNAVAILABLE and logs
    # an error; reading keeps working. Locally it points at the WireMock fake in compose.yaml.
    tickets_url: str | None = None
    tickets_timeout_s: float = 2.0

    # G4's RabbitMQ, amqps://USER:PASSWORD@HOST:5671/ in production. Unset: the consumer logs an
    # error and doesn't start (the API is unaffected).
    broker_url: str | None = None
    # G2's exchange (confirmed by G2): durable, topic, routing key = message type.
    broker_exchange: str = "events"
    broker_queue: str = "reviews"  # our own durable queue


def sqlalchemy_url(url: str) -> URL:
    """Neon hands out `postgresql://` URLs; point SQLAlchemy at the psycopg 3 driver."""
    return make_url(url).set(drivername="postgresql+psycopg")


settings = Settings()
