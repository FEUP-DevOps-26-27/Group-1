from pydantic import Field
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

    # Retries of messages the consumer failed to handle (dlq.py). The defaults are the ones in the
    # report. Use a small delay (RETRY_BASE_DELAY_S=2) to watch the whole cycle in a demo.
    retry_max_attempts: int = Field(5, ge=1)  # failed attempts before the dead-letter queue
    retry_base_delay_s: float = Field(30.0, ge=0)  # wait after the 1st failure; doubles each time
    retry_poll_s: float = Field(10.0, gt=0)  # how often the retry loop looks for due messages


def sqlalchemy_url(url: str) -> URL:
    """Neon hands out `postgresql://` URLs; point SQLAlchemy at the psycopg 3 driver."""
    return make_url(url).set(drivername="postgresql+psycopg")


settings = Settings()
