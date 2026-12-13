from pydantic import Field
from pydantic_settings import BaseSettings
from sqlalchemy import URL, make_url


class Settings(BaseSettings):
    """Read from the environment. `make` loads config/<ENV>.env (committed, no secrets) and, for
    dev and prod, the Neon credentials in .env.dev / .env.prod (pulled by `make setup`)."""

    database_url: str  # pooled connection, used by the app
    database_url_unpooled: str  # direct connection, used by migrations

    # G3 Tickets (report §5.3.1). Unset: creating a review answers 503 TICKETS_UNAVAILABLE and logs
    # an error, and no review invitations are sent; reading keeps working. Locally it points at
    # the WireMock fake in compose.yaml.
    tickets_url: str | None = None
    tickets_timeout_s: float = Field(2.0, gt=0)  # for the whole request

    # G4 Notifications (report §5.3.2), which emails the review invitations. Unset: the invitation
    # job doesn't start (it logs an error). Locally it points at the WireMock fake in compose.yaml.
    notifications_url: str | None = None
    notifications_timeout_s: float = Field(5.0, gt=0)  # for the whole request

    # Both clients (clients/http.py): after CIRCUIT_FAILURE_THRESHOLD failures in a row (timeouts,
    # connection errors, 5xx), a client stops calling its service for CIRCUIT_RESET_S seconds, then
    # lets one trial call through (clients/breaker.py).
    circuit_failure_threshold: int = Field(5, ge=1)
    circuit_reset_s: float = Field(30.0, gt=0)

    # The review invitation job (invitations.py), a task of the API process like the consumer. Every
    # INVITATIONS_INTERVAL_S it invites the attendees of the Events that ended 2 h ago. The emails
    # link to {FRONTEND_URL}/events/{eventId}/review; unset, they carry no link. The tests switch
    # the job off.
    invitations_enabled: bool = True
    invitations_interval_s: float = Field(600.0, gt=0)
    frontend_url: str | None = None

    # G4's API Gateway (report §6), which signs the login tokens. The API checks each token against
    # the public keys at {GATEWAY_URL}/.well-known/jwks.json and requires `iss` to be this URL.
    # Unset: requests that need a login answer 503 AUTH_UNAVAILABLE; reads keep working.
    gateway_url: str | None = None

    # G4's RabbitMQ, amqps://USER:PASSWORD@HOST:5671/ in production. Unset: the consumer logs an
    # error and doesn't start (the API is unaffected).
    broker_url: str | None = None
    # G2's exchange (confirmed by G2; created by G4): topic, routing key = message type.
    broker_exchange: str = "events"
    # Our own durable queue. G4 lets us declare only `g1.*` queues; its dead letters go to
    # `<queue>.dlq`.
    broker_queue: str = "g1.events"
    # The consumer runs inside the API process (main.py), because Render's free tier has no
    # background workers. The tests switch it off.
    consumer_enabled: bool = True

    # Render sets this to the service's public URL. When set, the API requests its own /health
    # every 10 minutes so the free instance never spins down (keepalive.py).
    render_external_url: str | None = None

    # /docs, /redoc and /openapi.json. With DOCS_PASSWORD set (production) they ask for these
    # credentials (HTTP Basic); without it (local, dev) they are open.
    docs_username: str = "docs"
    docs_password: str | None = None

    # Retries of messages the consumer failed to handle (dlq.py). The defaults are the ones in the
    # report. Use a small delay (RETRY_BASE_DELAY_S=2) to watch the whole cycle in a demo.
    retry_max_attempts: int = Field(5, ge=1)  # failed attempts before the dead-letter queue
    retry_base_delay_s: float = Field(30.0, ge=0)  # wait after the 1st failure; doubles each time
    retry_poll_s: float = Field(10.0, gt=0)  # how often the retry loop looks for due messages


def sqlalchemy_url(url: str) -> URL:
    """Neon hands out `postgresql://` URLs; point SQLAlchemy at the psycopg 3 driver."""
    return make_url(url).set(drivername="postgresql+psycopg")


settings = Settings()
