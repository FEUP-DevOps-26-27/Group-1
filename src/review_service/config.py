from typing import Literal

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

    # G4's API Gateway (report §6), which signs the login tokens. The API checks each token against
    # the public keys at {GATEWAY_URL}/.well-known/jwks.json and requires `iss` to be this URL.
    # Unset: requests that need a login answer 503 AUTH_UNAVAILABLE; reads keep working.
    gateway_url: str | None = None
    # The tokens' `iss`, when it isn't GATEWAY_URL. In G4's local platform the Gateway is reached as
    # http://gateway:8080 inside Docker but signs tokens with iss=http://localhost:8080.
    jwt_issuer: str | None = None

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
    # Who attended an Event (WP5, ticket_holders/): G3's exchange (created by G4), and our own
    # queue on it for TicketsIssued and TicketsCancelled. Same BROKER_URL and CONSUMER_ENABLED.
    tickets_exchange: str = "ticketing.events"
    tickets_queue: str = "g1.tickets"

    # Review invitation emails (WP5, clients/notifications.py). G4's Users service gives the
    # attendee's name and email address (clients/users.py): G4's direct URL for service-to-service
    # lookups, not the Gateway, and the service key G4 sends privately (secret).
    users_url: str | None = None
    users_service_key: str | None = None
    users_timeout_s: float = 5.0
    # Mailtrap sends the emails over its HTTPS API (clients/email.py): Render's free tier blocks
    # SMTP. MAILTRAP_API_TOKEN is secret. With MAILTRAP_SANDBOX_ID set, the emails land in that
    # Sandbox and aren't delivered; unset, Email Sending delivers them, from a domain verified in
    # Mailtrap. MAIL_FROM is the From address, e.g. "DCN Reviews <reviews@example.org>".
    # MAILTRAP_REGION is the account's region, chosen when it was created: its token only works
    # with that region's hosts. EU is preselected when signing up from an EU country.
    mailtrap_api_token: str | None = None
    mailtrap_sandbox_id: str | None = None
    mailtrap_region: Literal["eu", "global"] = "eu"
    mail_from: str | None = None
    mail_timeout_s: float = 10.0
    # Circuit breakers on G4's Users service and Mailtrap (#28, clients/breaker.py): after
    # CIRCUIT_FAILURE_THRESHOLD failures in a row, calls fail at once for CIRCUIT_OPEN_S seconds
    # and the invitation job waits for its next run without using any attempts; then one trial
    # call closes the circuit if it works. USERS_TIMEOUT_S and MAIL_TIMEOUT_S are each call's
    # deadline.
    circuit_failure_threshold: int = 3
    circuit_open_s: float = 60.0
    # The review invitation job (WP5, invitations.py), in the API process: a run at startup, then
    # every INVITATIONS_INTERVAL_S. It needs the settings above; without them it doesn't start.
    # REVIEW_LINK is the page where an attendee reviews the Event, with {eventId} in it: G4's
    # frontend opens an Event with its review form at /events?event={eventId}. Unset: the email
    # has no link. Nobody is emailed more than INVITATIONS_MAX_AGE_DAYS after an Event's invite
    # time (say the job was off): older Events are marked done. The tests switch the job off.
    # An Event's invite time is INVITATIONS_DELAY_MIN after it ended (report §5.1: 2 h); set when
    # G2's EventCompleted is consumed, so a new value applies to Events that end from then on.
    invitations_enabled: bool = True
    invitations_delay_min: float = Field(120.0, ge=0)
    invitations_interval_s: float = 600.0
    invitations_max_age_days: float = 7.0
    review_link: str | None = None

    # Render sets this to the service's public URL. When set, the API requests its own /health
    # every 10 minutes so the free instance never spins down (keepalive.py).
    render_external_url: str | None = None

    # /docs, /redoc and /openapi.json. With DOCS_PASSWORD set (production) they ask for these
    # credentials (HTTP Basic); without it (local, dev) they are open.
    docs_username: str = "docs"
    docs_password: str | None = None

    # Logs (observability/logs.py): `json` (one object per line, with request_id and trace_id) or
    # `text` for reading on a terminal; and the level. Tracing uses the standard OTEL_* variables
    # (observability/tracing.py), read by OpenTelemetry itself.
    log_format: Literal["json", "text"] = "json"
    log_level: str = "INFO"

    # Retries of messages the consumer failed to handle (dlq.py). The defaults are the ones in the
    # report. Use a small delay (RETRY_BASE_DELAY_S=2) to watch the whole cycle in a demo.
    retry_max_attempts: int = Field(5, ge=1)  # failed attempts before the dead-letter queue
    retry_base_delay_s: float = Field(30.0, ge=0)  # wait after the 1st failure; doubles each time
    retry_poll_s: float = Field(10.0, gt=0)  # how often the retry loop looks for due messages


def sqlalchemy_url(url: str) -> URL:
    """Neon hands out `postgresql://` URLs; point SQLAlchemy at the psycopg 3 driver."""
    return make_url(url).set(drivername="postgresql+psycopg")


def token_issuer() -> str | None:
    """The `iss` login tokens must carry: JWT_ISSUER, or GATEWAY_URL by default."""
    return settings.jwt_issuer or settings.gateway_url


settings = Settings()
