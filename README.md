# Review & Rating Service (G1)

FastAPI service for reviews and aggregate ratings of Events and Venues. Postgres lives on Neon, with two branches: `production` and `dev`; for manual testing everything can also run locally in Docker.

## Setup

Requires [uv](https://docs.astral.sh/uv/), Docker (e.g. `colima start`) and, for the Neon databases, the Neon CLI (`npm i -g neon`).

```sh
make local    # everything on this machine, with fakes: http://127.0.0.1:8000/docs
make dev      # on this machine, against Neon dev and the real services (first: `neon login`, `make setup`)
make down     # stop the Docker services
```

Both start the API with reload, and the broker consumer runs inside it; Ctrl-C stops both. Run `make` to list every target.

## Environments

`ENV` picks the configuration, `config/$(ENV).env` (committed, no secrets). Every target takes it, e.g. `make psql ENV=local`, `make test ENV=local`.

| `ENV` | Database | Broker, Tickets | Used for |
|---|---|---|---|
| `local` | Postgres in Docker, migrated by `make local` / `make up`, thrown away by `make down` | local RabbitMQ and a fake Tickets (Docker) | manual testing, no Neon or other groups needed |
| `dev` (default) | Neon `dev` branch, credentials in `.env.dev` (`make setup`) | the real ones: G4's broker (`BROKER_URL` in `.env.dev`, our queue `g1.reviews-dev`) and G3's Tickets (`TICKETS_URL` in `config/dev.env`, once G3 gives it) | trying things against the other groups, CI tests |
| `prod` | Neon `production` branch, credentials in `.env.prod` | — | deliberate one-off commands like `make psql ENV=prod`. The app itself runs on Render: `make api/run/consume ENV=prod` refuse |

In `dev`, `.env.dev` holds the secrets: `make setup` writes the Neon ones, and `BROKER_URL` goes there by hand (`make setup` keeps it). Without it the consumer logs an error and the API runs anyway; without `TICKETS_URL`, creating a review answers 503.

The fake Tickets (WireMock, on :8081) answers from `mocks/tickets/mappings/`: every user attended, except user `00000000-0000-0000-0000-000000000403` (didn't attend → `POST /reviews` answers 403) and `00000000-0000-0000-0000-000000000503` (Tickets drops the connection → 503). The API takes the user from the Gateway's headers, so send them yourself:

```sh
curl -X POST localhost:8000/api/v1/reviews -H "X-User-Id: $(uuidgen)" -H "X-User-Roles: USER" \
  -H "Content-Type: application/json" -d '{"eventId": "<an ended event>", "target": "EVENT", "rating": 5}'
```

## Broker consumer (WP3)

The consumer runs inside the API process (`consumer/service.py`, started by `main.py`), because Render's free tier has no background workers. It consumes G2's `EventCompleted` and `EventCancelled` from G4's RabbitMQ into `reviewable_events`. It skips repeats by `messageId` (`processed_messages`) and acks a message only after the database commit. The message contract lives in `src/review_service/consumer/messages.py`.

In production `BROKER_URL` is G4's broker (RabbitMQ 3.13 on Amazon MQ, TLS only: `amqps://USER:PASSWORD@HOST:5671/`), which G4 sends each group privately. Until we have it, it stays unset: the consumer then logs an error and doesn't start, and the API runs anyway. If the consumer stops (the broker is unreachable, or refuses our queue), it starts again after 10 s while the API keeps serving. `make consume` runs one in its own process; `CONSUMER_ENABLED=false` keeps it out of the API. G4's rules: our user is `g1-reviews`, our queues must start with `g1.`, and we don't declare other groups' exchanges, only check that they exist. So the consumer checks G2's `events` exchange (G2 creates it when it starts; until then the consumer logs an error and tries again every 10 s), declares our durable queue `g1.reviews` and binds it. RabbitMQ drops messages that match no queue, so in production the consumer must have bound `g1.reviews` before G2 publishes anything. Locally, `make up` (and so `make local`) creates the `events` exchange the way G2 does.

With `make local` running, in a second terminal:

```sh
make publish ENV=local type=completed                   # an Event ends → PROCESSED → ENDED
make publish ENV=local type=completed msg=<messageId>   # same messageId again → DUPLICATE
make publish ENV=local type=cancelled event=<eventId>   # → CANCELLED
make publish ENV=local type=invalid                     # → IGNORED (logged)
make publish ENV=local type=completed promoter=<userId> # choose the promoter's userId
```

Every consumer on the `g1.reviews` queue gets a share of the messages, so stop any other `make consume` first. Stop the API, publish, and the message waits in the queue until it starts again (RabbitMQ UI: http://localhost:15672, guest/guest). `make publish` refuses to send to any broker other than localhost. To see the rows, `make psql ENV=local`:

```sql
SELECT * FROM reviewable_events ORDER BY changed_at DESC LIMIT 5;
SELECT * FROM processed_messages ORDER BY processed_at DESC LIMIT 5;
```

## Production (Render)

Production is one free Render web service: the API, with the broker consumer inside. It listens on Render's port (`fastapi run --port $PORT`). Set these in Render's environment variables:

| Variable | Value |
|---|---|
| `DATABASE_URL`, `DATABASE_URL_UNPOOLED` | Neon `production` (from `.env.prod`) |
| `BROKER_URL` | G4's broker, `amqps://USER:PASSWORD@HOST:5671/` |
| `TICKETS_URL` | G3's Tickets |
| `DOCS_USERNAME`, `DOCS_PASSWORD` | the login for the docs |

- **Keep-alive.** Render spins a free service down after 15 minutes without requests, and waking it takes about a minute, longer than G4's Gateway waits. Render sets `RENDER_EXTERNAL_URL`, and with it the API requests its own `/health` every 10 minutes (`keepalive.py`), so it never goes idle.
- **Docs.** `/docs`, `/redoc` and `/openapi.json` ask for `DOCS_USERNAME` / `DOCS_PASSWORD` when `DOCS_PASSWORD` is set (HTTP Basic: the browser shows a login prompt). Locally they are open.

## Migrations on merge

`.github/workflows/migrate.yml` runs `alembic upgrade head` on the `production` and `dev` databases every time something is merged into `main` (and by hand from the Actions tab). Re-running is safe: a database that is already up to date is left alone. A failure on `dev` doesn't fail the run, because `dev` is often ahead of `main` (we migrate it from feature branches). Migrations reach production before the new code does, so keep them backwards compatible (add columns as nullable, drop things in a later PR).

## Tests on pull requests

`.github/workflows/test.yml` runs `pytest` on every pull request to `main` and again after each merge. Like `make test`, it uses the Neon dev database, so a PR that adds a migration needs it applied to dev first (`make migrate`).

## CI setup (once, needs admin on the repo)

Both workflows read `DATABASE_URL` and `DATABASE_URL_UNPOOLED`. The repository secrets hold the dev database's (used by the tests and the dev migration), and the `production` environment overrides them with production's.

```sh
gh secret set -f .env.dev                    # repository secrets: dev
gh api -X PUT repos/FEUP-DevOps-26-27/Group-1/environments/production
gh secret set -f .env.prod --env production  # production environment: prod
```

## Retries and dead-letter queue (WP4)

When the consumer fails to handle a message (the database is down, say), `dlq.capture_failure` stores it in `message_retries` and the consumer acks it. A retry loop next to the consumer, in the API process, then runs it again through the same handler, waiting 30 s after the 1st failed attempt, then 1 min, 2 min and 4 min. After the 5th failed attempt the message moves to `dead_letter_messages` with reason `MAX_RETRIES`. If the failure cannot be stored either, because the database is still down, the consumer hands the message back to the broker. The logic is in `src/review_service/dlq.py`, and the consumer calls it through `on_failure` in `consumer/rabbitmq.py`.

The timing comes from three optional variables (see `.env.example`): `RETRY_MAX_ATTEMPTS` (default 5), `RETRY_BASE_DELAY_S` (30, doubled after each failure) and `RETRY_POLL_S` (10). To watch a message go through all five attempts into the dead-letter queue in about 30 seconds, start the consumer with a short delay and publish a message the handler always fails on (its completion date overflows when the 2 h invitation delay is added):

```sh
RETRY_BASE_DELAY_S=2 RETRY_POLL_S=1 make local     # terminal 1: the API, with the consumer and the retry loop
make poison ENV=local                              # terminal 2
```

Handling is idempotent (`processed_messages`), so retrying or replaying a message that was already applied is skipped as a `DUPLICATE`.

An ADMIN manages the dead letters under `/api/v1/admin/dead-letters`. The Gateway only routes `/reviews*` and `/ratings*`, so call the service directly, sending `X-User-Id` and `X-User-Roles: ADMIN`. Like every endpoint of this service, these trust the identity headers, because we assume (report §6) that the service is reachable only through the Gateway, which validates the token and sets them. Enforcing that (private network, no public port) is part of the deployment, not of this repository.

A message that is not valid (broken JSON, a field of the wrong type) is not retried, because it would fail the same way every time. The consumer logs why (`IGNORED invalid message: ...`) and drops it, as report §5.1.1 says, so it never reaches the dead-letter queue. Only valid messages that kept failing end up there.

The endpoints:

| Endpoint | What it does |
|---|---|
| `GET /api/v1/admin/dead-letters?status=OPEN\|RESOLVED\|ALL&limit=&offset=` | Lists the messages we gave up on, newest first, 100 per page (`limit` up to 500). Default `OPEN` |
| `POST /api/v1/admin/dead-letters/{dlqId}/replay` | Runs the message through the handler now. If it works the message is resolved (`resolution` `REPLAYED`); if it fails again it stays open and the response is `502 REPLAY_FAILED` |
| `POST /api/v1/admin/dead-letters/{dlqId}/discard` | Gives up on the message. The row stays, with `resolvedAt`, `resolution` (`DISCARDED`) and `resolvedBy` (the admin's user id) set, as a record |

With `make local` or `make dev` running, from another terminal:

```sh
curl -H "X-User-Id: $(uuidgen)" -H "X-User-Roles: ADMIN" \
  "http://127.0.0.1:8000/api/v1/admin/dead-letters?status=ALL"
```

A user without the ADMIN role gets `403 FORBIDDEN`. To see the retries and dead letters themselves, run `make psql`:

```sql
SELECT message_id, attempts, last_error, last_failed_at FROM message_retries;
SELECT dlq_id, reason, attempts, last_error, resolved_at FROM dead_letter_messages ORDER BY dead_at DESC;
```
