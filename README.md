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

| `ENV` | Database | Broker, Tickets, Notifications | Used for |
|---|---|---|---|
| `local` | Postgres in Docker, migrated by `make local` / `make up`, thrown away by `make down` | stand-ins for G4's broker and Gateway, and fake Tickets and Notifications (Docker) | manual testing, no Neon or other groups needed |
| `dev` (default) | Neon `dev` branch, credentials in `.env.dev` (`make setup`) | the real ones: G4's Gateway (`GATEWAY_URL` in `config/dev.env`) and broker (`BROKER_URL` in `.env.dev`, our queue `g1.events.dev`), G3's Tickets (`TICKETS_URL` in `config/dev.env`, once G3 gives it) and G4's Notifications (`NOTIFICATIONS_URL`, likewise) | trying things against the other groups, CI tests |
| `prod` | Neon `production` branch, credentials in `.env.prod` | — | deliberate one-off commands like `make psql ENV=prod`. The app itself runs on Render: `make api/run/consume ENV=prod` refuse |

In `dev`, `.env.dev` holds the secrets: `make setup` writes the Neon ones, and `BROKER_URL` goes there by hand (`make setup` keeps it). Without it the consumer logs an error and the API runs anyway; without `TICKETS_URL`, creating a review answers 503.

The fake Tickets (WireMock, on :8081) answers from `mocks/tickets/mappings/`: every user attended, except user `00000000-0000-0000-0000-000000000403` (didn't attend → `POST /reviews` answers 403) and `00000000-0000-0000-0000-000000000503` (Tickets drops the connection → 503). Asked who attended an Event (for the review invitations), it names two users: the demo user of `make token` and `...0503`. The fake Notifications (WireMock, on :8082, `mocks/notifications/mappings/`) accepts every email except `...0503`'s (503), and sends none.

## Logins

G4's Gateway routes `/reviews` and `/reviews/*` to us, after our base URL `https://<host>/api/v1` (so `$GATEWAY/reviews/42` reaches `/api/v1/reviews/42`), only for logged-in users, and forwards their token unchanged (G4's integration guide). It doesn't route `/ratings` yet. Writes need it as `Authorization: Bearer <token>`; reads need none. `auth.py` checks it like G4 asks every service to: an RS256 signature from one of G4's public keys (`$GATEWAY_URL/.well-known/jwks.json`, cached for 5 minutes), issuer `GATEWAY_URL`, audience `dcn-event-platform`, not expired (tokens last 1 hour). The user is the token's `sub`; its `roles` (`client`, `venue-manager`, `admin`) matter only for `admin`, who may delete any review and manage the dead-letter queue. `X-User-*` headers are ignored. A bad or missing token is `401 UNAUTHENTICATED`; if G4's keys can't be fetched, writes answer `503 AUTH_UNAVAILABLE` and reads keep working.

With `ENV=local`, `make token` signs tokens like G4's (its key pair is made on first use, in `.local/`) and the Gateway stand-in on :8080 serves the public half. In Swagger, click **Authorize** and paste one:

```sh
make token                         # a client (always the same demo user)
make token roles=admin             # an admin
make token user=$(uuidgen)         # another user

TOKEN=$(make -s token)
curl -X POST localhost:8000/api/v1/reviews -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"eventId": "<an ended event>", "target": "EVENT", "rating": 5}'
```

The stand-ins use the same ports, users and passwords as G4's local platform (their repo: `docker compose up -d --build`). To try against theirs, `docker compose stop gateway rabbitmq`, start it with `G1_URL=http://host.docker.internal:8000/api/v1`, and get a token from its `POST /users/login`. With `ENV=dev` the token comes from the real Gateway's `POST /users/login`.

## Broker consumer (WP3)

The consumer runs inside the API process (`consumer/service.py`, started by `main.py`), because Render's free tier has no background workers. It consumes G2's `EventCompleted` and `EventCancelled` from G4's RabbitMQ into `reviewable_events`, following G4's broker rules: G2's `events` exchange already exists (G4 creates it), so we only check it; our queue is `g1.events`, durable, with `g1.dlx` as its dead-letter exchange, which routes rejected messages to `g1.events.dlq`. It skips repeats by `messageId` (`processed_messages`) and acks a message only after the database commit. The message contract lives in `src/review_service/consumer/messages.py`.

In production `BROKER_URL` is G4's broker (RabbitMQ 3.13 on Amazon MQ, TLS only: `amqps://USER:PASSWORD@HOST:5671/`), which G4 sends each group privately. Until we have it, it stays unset: the consumer then logs an error and doesn't start, and the API runs anyway. If the consumer stops (the broker is unreachable, or refuses our queue), it starts again after 10 s while the API keeps serving. `make consume` runs one in its own process; `CONSUMER_ENABLED=false` keeps it out of the API. RabbitMQ drops messages that match no queue, so in production the consumer must have started once (declaring and binding `g1.events`) before G2 publishes anything.

With `make local` running, in a second terminal:

```sh
make publish ENV=local type=completed                   # an Event ends → PROCESSED → ENDED
make publish ENV=local type=completed msg=<messageId>   # same messageId again → DUPLICATE
make publish ENV=local type=cancelled event=<eventId>   # → CANCELLED
make publish ENV=local type=invalid                     # → IGNORED (logged, then in g1.events.dlq)
make publish ENV=local type=completed promoter=<userId> # choose the promoter's userId
```

`make publish` publishes as G2 does (user `g2-events`), and only to the local broker. Every consumer on `g1.events` gets a share of the messages, so stop any other `make consume` first. Stop the API, publish, and the message waits in the queue until it starts again (RabbitMQ UI: http://localhost:15672, `dcn_admin` / `local-dev-password`). To see the rows, `make psql ENV=local`:

```sql
SELECT * FROM reviewable_events ORDER BY changed_at DESC LIMIT 5;
SELECT * FROM processed_messages ORDER BY processed_at DESC LIMIT 5;
```

## Production (Render)

Production is one free Render web service: the API, with the broker consumer inside. It listens on Render's port (`fastapi run --port $PORT`). Set these in Render's environment variables:

| Variable | Value |
|---|---|
| `DATABASE_URL`, `DATABASE_URL_UNPOOLED` | Neon `production` (from `.env.prod`) |
| `GATEWAY_URL` | G4's Gateway, `https://lo3ybtubmd.execute-api.eu-north-1.amazonaws.com` |
| `BROKER_URL` | G4's broker, `amqps://g1-reviews:PASSWORD@HOST:5671/` |
| `TICKETS_URL` | G3's Tickets |
| `NOTIFICATIONS_URL` | G4's Notifications, which emails the review invitations |
| `FRONTEND_URL` | the frontend, for the link in the invitation emails |
| `DOCS_USERNAME`, `DOCS_PASSWORD` | the login for the docs |

- **Deploys.** GitHub Actions deploys every merge into `main`, after the tests and migrations pass (see [Deploy on merge](#deploy-on-merge)).
- **Keep-alive.** Render spins a free service down after 15 minutes without requests, and waking it takes about a minute, longer than G4's Gateway waits. Render sets `RENDER_EXTERNAL_URL`, and with it the API requests its own `/health` every 10 minutes (`keepalive.py`), so it never goes idle.
- **Docs.** `/docs`, `/redoc` and `/openapi.json` ask for `DOCS_USERNAME` / `DOCS_PASSWORD` when `DOCS_PASSWORD` is set (HTTP Basic: the browser shows a login prompt). Locally they are open.

## Deploy on merge

Every merge into `main` runs `.github/workflows/deploy.yml`, one step after the other, each only if the previous one passed:

1. **Tests** (`test.yml`).
2. **Migrations** (`migrate.yml`) on the `production` and `dev` databases.
3. **Deploy:** it calls Render's deploy hook with the commit (`ref`), so Render deploys exactly that commit. Render answers at once and builds in the background, so follow the build in the service's Events on Render.

A red build never reaches production, and production's database is migrated before the new code starts. To deploy `main` again, run the Deploy workflow by hand from the Actions tab. Render's own auto-deploy is off: calling the hook with a commit turns it off.

## Migrations

`.github/workflows/migrate.yml` runs `alembic upgrade head` on the `production` and `dev` databases, after the tests of every merge into `main` (and by hand from the Actions tab). Re-running is safe: a database that is already up to date is left alone. A failure on `dev` doesn't fail the run, because `dev` is often ahead of `main` (we migrate it from feature branches). Migrations reach production before the new code does, so keep them backwards compatible: the old code keeps running on the new schema until the deploy finishes (add columns as nullable, drop things in a later PR).

## Tests on pull requests

`.github/workflows/test.yml` runs `pytest` on every pull request to `main`, and again after each merge, as the first step of the Deploy workflow. Like `make test`, it uses the Neon dev database, so a PR that adds a migration needs it applied to dev first (`make migrate`).

## CI setup (once, needs admin on the repo)

The tests and migrations read `DATABASE_URL` and `DATABASE_URL_UNPOOLED`. The repository secrets hold the dev database's (used by the tests and the dev migration), and the `production` environment overrides them with production's. The deploy reads `RENDER_DEPLOY_HOOK_URL` from the `production` environment: the deploy hook in the service's Settings on Render.

```sh
gh secret set -f .env.dev                    # repository secrets: dev
gh api -X PUT repos/FEUP-DevOps-26-27/Group-1/environments/production
gh secret set -f .env.prod --env production  # production environment: prod
gh secret set RENDER_DEPLOY_HOOK_URL --env production   # paste the deploy hook when asked
```

## Retries and dead-letter queue (WP4)

When the consumer fails to handle a message (the database is down, say), `dlq.capture_failure` stores it in `message_retries` and the consumer acks it. A retry loop next to the consumer, in the API process, then runs it again through the same handler, waiting 30 s after the 1st failed attempt, then 1 min, 2 min and 4 min. After the 5th failed attempt the message moves to `dead_letter_messages` with reason `MAX_RETRIES`. If the failure cannot be stored either, because the database is still down, the consumer hands the message back to the broker. The logic is in `src/review_service/dlq.py`, and the consumer calls it through `on_failure` in `consumer/rabbitmq.py`.

The timing comes from three optional variables (see `.env.example`): `RETRY_MAX_ATTEMPTS` (default 5), `RETRY_BASE_DELAY_S` (30, doubled after each failure) and `RETRY_POLL_S` (10). To watch a message go through all five attempts into the dead-letter queue in about 30 seconds, start the consumer with a short delay and publish a message the handler always fails on (its completion date overflows when the 2 h invitation delay is added):

```sh
RETRY_BASE_DELAY_S=2 RETRY_POLL_S=1 make local     # terminal 1: the API, with the consumer and the retry loop
make poison ENV=local                              # terminal 2
```

Handling is idempotent (`processed_messages`), so retrying or replaying a message that was already applied is skipped as a `DUPLICATE`.

A user with the `admin` role manages the dead letters under `/api/v1/admin/dead-letters`. The Gateway routes only `/reviews*` to us, so call the service directly, with the same login token as any other request.

A message that is not valid (broken JSON, a field of the wrong type) is not retried, because it would fail the same way every time. The consumer logs why (`IGNORED invalid message: ...`) and rejects it, so the broker moves it to `g1.events.dlq`, as G4's rules ask; it never reaches the database's dead-letter table. Only valid messages that kept failing end up there.

The endpoints:

| Endpoint | What it does |
|---|---|
| `GET /api/v1/admin/dead-letters?status=OPEN\|RESOLVED\|ALL&limit=&offset=` | Lists the messages we gave up on, newest first, 100 per page (`limit` up to 500). Default `OPEN` |
| `POST /api/v1/admin/dead-letters/{dlqId}/replay` | Runs the message through the handler now. If it works the message is resolved (`resolution` `REPLAYED`); if it fails again it stays open and the response is `502 REPLAY_FAILED` |
| `POST /api/v1/admin/dead-letters/{dlqId}/discard` | Gives up on the message. The row stays, with `resolvedAt`, `resolution` (`DISCARDED`) and `resolvedBy` (the admin's user id) set, as a record |

With `make local` or `make dev` running, from another terminal:

```sh
curl -H "Authorization: Bearer $(make -s token roles=admin)" \
  "http://127.0.0.1:8000/api/v1/admin/dead-letters?status=ALL"
```

A user without the `admin` role gets `403 FORBIDDEN`. To see the retries and dead letters themselves, run `make psql`:

```sql
SELECT message_id, attempts, last_error, last_failed_at FROM message_retries;
SELECT dlq_id, reason, attempts, last_error, resolved_at FROM dead_letter_messages ORDER BY dead_at DESC;
```

## Tickets, Notifications and review invitations (WP5)

We call two services directly, with `X-Service-Name: reviews` (report §5.3). Each has a client in `src/review_service/clients/`, the only place that knows its contract:

| Client | Call | Used by |
|---|---|---|
| `TicketsClient.has_attended` | `GET /api/v1/tickets?eventId=&userId=&status=VALIDATED` (G3): did this user attend? | `POST /reviews` |
| `TicketsClient.list_attendees` | `GET /api/v1/tickets?eventId=&status=VALIDATED` (G3): who attended? | the invitation job |
| `NotificationsClient.send_review_invitation` | `POST /api/v1/notifications` (G4): email a user, by userId, an invitation to review an Event | the invitation job |

**Resilience.** Both clients share `clients/http.py`:

- **Timeout.** A deadline for the whole request (`TICKETS_TIMEOUT_S`, 2 s; `NOTIFICATIONS_TIMEOUT_S`, 5 s), not only for each read.
- **Circuit breaker** (`clients/breaker.py`). After `CIRCUIT_FAILURE_THRESHOLD` (5) failures in a row (timeouts, connection errors, 5xx), the client stops calling the service for `CIRCUIT_RESET_S` (30 s) and fails at once. Then it lets one trial call through: if that works the circuit closes, otherwise it stays open for another 30 s. A 4xx doesn't count, because the service is up. While Tickets' circuit is open, `POST /reviews` answers `503 TICKETS_UNAVAILABLE` at once. Each client has one breaker, shared by the API and the job, in memory.

To watch it, run `make demo-breaker` while `make local` runs. It slows the fake Tickets down past the 2 s deadline and creates reviews: the first 5 wait 2 s and answer 503, then the circuit is open and the next ones answer 503 at once, without calling Tickets. Once Tickets is fast again and 30 s have passed, one trial call goes through and the circuit closes (201). The API logs each change (`Tickets circuit opened`, `Tickets circuit closed`). For a shorter wait, give both the same setting: `CIRCUIT_RESET_S=10 make local` and `CIRCUIT_RESET_S=10 make demo-breaker`.

**The invitation job** (`invitations.py`) runs inside the API, like the consumer: once at startup, then every `INVITATIONS_INTERVAL_S` (10 min). Each run (report Flow C):

1. Finds the ENDED Events whose `invite_after` (2 h after they ended) has passed and whose `invites_done` is false. Cancelled Events are never picked up.
2. Asks Tickets who attended each one, inserts a `PENDING` row in `review_invitations` per attendee (not the promoter), and sets `invites_done`, all in one transaction. If Tickets doesn't answer, the Event is tried again on the next run.
3. Asks G4 to email each `PENDING` invitation, with a link to `{FRONTEND_URL}/events/{eventId}/review`, and marks it `SENT`. An attendee who has reviewed the Event (or its Venue) by then is `SKIPPED`, and so is everyone if the Event was cancelled since.

If G4 doesn't accept an email, the invitation stays `PENDING` with one more `attempts` and is retried on the next run. After 3 attempts it is `FAILED`. While G4's circuit is open nothing is sent and no attempt is counted: the run stops, and the next one carries on.

Each attendee gets one email per Event. The primary key `(event_id, user_id)` stops an attendee being inserted twice. Each invitation is also locked while it is sent (`SKIP LOCKED`), so two instances can't send the same one. If we crash after G4 accepted an email but before marking it `SENT`, the next run sends it again with the same `Idempotency-Key` header, which G4 can use to drop the repeat. The job needs `TICKETS_URL` and `NOTIFICATIONS_URL`. Without them it logs an error and doesn't start, and the API is unaffected. `INVITATIONS_ENABLED=false` keeps it out of the API.

To watch it locally, start the API with a short interval and make an ended Event due at once:

```sh
INVITATIONS_INTERVAL_S=10 make local                   # terminal 1
make publish ENV=local type=completed                  # terminal 2: an Event ends (invited in 2 h...)
make psql ENV=local                                    # ...so bring that forward:
```

```sql
UPDATE reviewable_events SET invite_after = now() WHERE NOT invites_done AND status = 'ENDED';
-- within 10 s: the demo user SENT; ...0503 PENDING, then FAILED after 3 attempts
SELECT user_id, status, attempts, sent_at FROM review_invitations;
```

What the fake G4 received is at http://localhost:8082/__admin/requests.

## API docs

With `make local` or `make dev` running, Swagger UI is at http://127.0.0.1:8000/docs (try requests from the browser) and ReDoc at http://127.0.0.1:8000/redoc.

The OpenAPI document is committed as `openapi.json`. After changing the API, run `make openapi`: a test fails while the file is out of date.
