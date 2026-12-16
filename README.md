# Review & Rating Service (G1)

FastAPI service for reviews and aggregate ratings of Events and Venues. Postgres lives on Neon, with two branches: `production` and `dev`; for manual testing everything can also run locally in Docker.

## Setup

Requires [uv](https://docs.astral.sh/uv/), Docker (e.g. `colima start`) and, for the Neon databases, the Neon CLI (`npm i -g neon`).

```sh
make local    # everything on this machine, with fakes: http://127.0.0.1:8000/docs
make dev      # on this machine, against Neon dev and the real services (first: `neon login`, `make setup`)
make down     # stop the Docker services (their data is kept)
```

Both start the API with reload, and the broker consumer runs inside it; Ctrl-C stops both. Run `make` to list every target.

### The whole subsystem in Docker

From a fresh clone, with only Docker installed (no uv, no `.env`: every value is a local one in `compose.yaml`):

```sh
docker compose up -d --build    # or `make stack`, which also waits until everything is healthy
```

That builds the API image from the `Dockerfile` and starts, in order: Postgres and RabbitMQ (G4's broker stand-in), the fake Tickets, the Gateway and Users stand-ins, `gateway-keys` (makes the Gateway's key pair once, see [Logins](#logins)), `migrate` (applies the Alembic migrations, then exits), and the `api` on http://localhost:8000/docs, with the broker consumer inside, once the migrations succeeded. Next to them run Prometheus (:9090), Grafana (:3000) and Jaeger (:16686), see [Observability](#observability-wp6). `docker compose ps` shows them; `api`, `postgres`, `rabbitmq`, `prometheus` and `grafana` report `healthy`.

Postgres, RabbitMQ, Prometheus and Grafana keep their data in named volumes (`postgres-data`, `rabbitmq-data`, `prometheus-data`, `grafana-data`), so `docker compose down` (`make down`) and `up` again find the same reviews, events and queues. `docker compose down --volumes` (`make reset-local`) deletes them.

The API container knows the Gateway as `http://gateway:8080`, so its tokens are signed for that issuer: `make token docker=1`. `make local` and the API container both use :8000, so run one at a time (`make up` starts only the infrastructure).

## Environments

`ENV` picks the configuration, `config/$(ENV).env` (committed, no secrets). Every target takes it, e.g. `make psql ENV=local`, `make test ENV=local`.

| `ENV` | Database | Broker, Tickets | Used for |
|---|---|---|---|
| `local` | Postgres in Docker, migrated by `make local` / `make up`, kept in a volume across `make down` (`make reset-local` deletes it) | stand-ins for G4's broker, Gateway and Users, and a fake Tickets (Docker) | manual testing, no Neon or other groups needed |
| `dev` (default) | Neon `dev` branch, credentials in `.env.dev` (`make setup`) | the real ones: G4's Gateway (`GATEWAY_URL` in `config/dev.env`) and broker (`BROKER_URL` in `.env.dev`, our queue `g1.events.dev`), and G3's Tickets (through the Gateway) | trying things against the other groups |
| `prod` | Neon `production` branch, credentials in `.env.prod` | — | deliberate one-off commands like `make psql ENV=prod`. The app itself runs on Render: `make api/run/consume ENV=prod` refuse |

In `dev`, `.env.dev` holds the secrets: `make setup` writes the Neon ones, and `BROKER_URL` goes there by hand (`make setup` keeps it). Without it the consumer logs an error and the API runs anyway.

To check that the user attended, `POST /reviews` asks G3's Ticketing as the user: `GET /tickets/me?eventId=<id>` through G4's Gateway (which routes `/tickets/*` to G3), with the user's own login token, since G3 has no endpoint for other services to ask about any user. A ticket that is `VALID`, or that G3 marked `EXPIRED` when the Event completed, means they attended; `RETURNED` and `CANCELLED` don't count. Locally the Gateway stand-in passes `/tickets/*` on to a fake G3 (WireMock, `mocks/tickets/mappings/`): the user attended every Event, except Event `00000000-0000-0000-0000-000000000403` (their ticket was returned → `POST /reviews` answers 403) and `00000000-0000-0000-0000-000000000503` (Tickets drops the connection → 503).

## Logins

G4's Gateway routes `/reviews` and `/reviews/*` to us, after our base URL `https://<host>/api/v1` (so `$GATEWAY/reviews/42` reaches `/api/v1/reviews/42`), only for logged-in users, and forwards their token unchanged (G4's integration guide). It routes `/ratings` and `/ratings/*` to us too. Writes need it as `Authorization: Bearer <token>`; reads need none. `auth.py` checks it like G4 asks every service to: an RS256 signature from one of G4's public keys (`$GATEWAY_URL/.well-known/jwks.json`, cached for 5 minutes), issuer `GATEWAY_URL`, audience `dcn-event-platform`, not expired (tokens last 1 hour). The user is the token's `sub`; its `roles` (`client`, `venue-manager`, `admin`) matter only for `admin`, who may delete any review and manage the dead-letter queue. `X-User-*` headers are ignored. A bad or missing token is `401 UNAUTHENTICATED`; if G4's keys can't be fetched, writes answer `503 AUTH_UNAVAILABLE` and reads keep working.

With `ENV=local`, `make token` signs tokens like G4's (its key pair is made on first use, in `.local/`) and the Gateway stand-in on :8080 serves the public half. In Swagger, click **Authorize** and paste one:

```sh
make token                         # a client (always the same demo user)
make token roles=admin             # an admin
make token user=$(uuidgen)         # another user

TOKEN=$(make -s token)
curl -X POST localhost:8000/api/v1/reviews -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"eventId": "<an ended event>", "target": "EVENT", "rating": 5}'
```

The stand-ins use the same ports and users as G4's local platform, but fixed passwords: G4's are random, one per machine, in its `dcn_architecture/.env`. To try against theirs, use `make integration` ([below](#together-with-g4s-local-platform)) and get a token from its Gateway's `POST /users/login`. With `ENV=dev` the token comes from the real Gateway's `POST /users/login`.

### Who can't review, in production

`make demo` sends production, through G4's Gateway with tokens from G4's Users service, the requests our rules refuse, and prints each answer. The users are G4 accounts made for the demo: `UserNotLoggedIn@gmail.com` sends no token, `UserWithNoTickets@gmail.com` holds no ticket, and `johndevops@gmail.com` (or `reviewer=<email>`) has already reviewed something. They share one password, `DEMO_PASSWORD` in the git-ignored `.env` (see `.env.example`); unset, it asks for it. No token is printed. `make demo verbose=1` also prints each request as sent (method, URL, whose token, body) and the answer's whole body, such as the error's `detail`.

| Request | Answer |
|---|---|
| No token, through the Gateway / straight to us | 401 from G4's Gateway / `401 UNAUTHENTICATED` |
| An Event that hasn't ended (PUBLISHED at G2) | `422 EVENT_NOT_ENDED` |
| An Event G2 cancelled | `422 EVENT_CANCELLED` |
| Rating 9, target `PLACE` | `400 VALIDATION_ERROR` |
| An ended Event without a ticket (G3, through the Gateway) | `403 NOT_ATTENDEE` |
| Edit or delete someone else's review | `403 NOT_AUTHOR` |
| The dead-letter queue as a client | `403 FORBIDDEN` |
| The reviewer reviews the same again | `409 ALREADY_REVIEWED` |

Nothing is created or changed. The one request that could succeed, the ended Event, is skipped if G3 says the user holds a ticket for it. Each request's `X-Request-ID` starts with `demo-rules-`, and becomes its `request_id` in our logs, so searching Render's logs for `demo-rules` shows each one arrive and be refused (except the first, which G4's Gateway refuses itself).

### Together with G4's local platform

`compose.integration.yaml` runs our service inside G4's local platform ([their repo](https://github.com/FEUP-DevOps-26-27/group4), cloned next to this one as `../group4`, or `G4_REPO=<path>`): their Gateway, Users service and RabbitMQ, plus our Postgres, migrations and API. Their Gateway forwards `/reviews` and `/ratings` to our container (`G1_URL` in `integration/g4.env`).

G4's platform has no fixed passwords: once, in G4's repo, `node dcn_architecture/scripts/init-secrets.mjs` (Node.js 22+) writes its `dcn_architecture/.env` (git-ignored), with a random password for each database and broker user, ours included. `compose.integration.yaml` reads them from there, as G4's own `compose.integration.yaml` does: our block is `integration/g1.yaml`, with the same variables as G4's copy of it.

```sh
(cd ../group4 && node dcn_architecture/scripts/init-secrets.mjs)   # once
make down          # it uses the same host ports
make integration      # G4's Gateway on http://localhost:8080, our API on http://localhost:8001
make integration-down
```

To publish as G2 and G3 into G4's broker, the scripts need those groups' passwords from the same file:

```sh
make publish ENV=local g4=1 type=completed
uv run --env-file config/local.env --env-file ../group4/dcn_architecture/.env python scripts/ticket_holders.py issued --event <eventId> --user <userId>
```

Two settings make it fit G4's platform: `JWT_ISSUER=http://localhost:8080`, because their Users service signs tokens with that issuer while we fetch the keys from `http://gateway:8080` inside Docker; and the request ID, which their Gateway sends as `X-Correlation-ID`: we use it as our `request_id`, so one ID shows up in their Gateway's log and in ours. Attendance is checked through their Gateway, so creating a review answers `503 TICKETS_UNAVAILABLE` unless G3's Ticketing runs in the stack too.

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
| `DATABASE_URL`, `DATABASE_URL_UNPOOLED` | both the pooled URL of `reviews_api` on Neon `production` (see [Least-privilege database user](#least-privilege-database-user-wp6)), not the owner's from `.env.prod` |
| `GATEWAY_URL` | G4's Gateway, `https://lo3ybtubmd.execute-api.eu-north-1.amazonaws.com`: the login keys, and G3's `/tickets/me` for attendance |
| `BROKER_URL` | G4's broker, `amqps://g1-reviews:PASSWORD@HOST:5671/` |
| `DOCS_USERNAME`, `DOCS_PASSWORD` | the login for the docs |
| `USERS_URL` | G4's direct Users URL, as in `config/dev.env` (see [Review invitation emails](#review-invitation-emails-wp5)) |
| `USERS_SERVICE_KEY` | the key G4 sends privately |
| `MAILTRAP_API_TOKEN`, `MAIL_FROM` | Mailtrap's token, and the sender: on a domain verified in Mailtrap, unless the emails stay in the Sandbox |
| `MAILTRAP_SANDBOX_ID` | to keep the emails in that Mailtrap Sandbox instead of delivering them |
| `MAILTRAP_REGION` | `global` only if the Mailtrap account isn't in the EU region (the default, `eu`) |
| `REVIEW_LINK` | `https://d1ttfjw3d5itsj.cloudfront.net/events?event={eventId}`, the review link in the emails |
| `INVITATIONS_DELAY_MIN`, `INVITATIONS_INTERVAL_S` | optional: how many minutes after an Event ends its attendees are invited (read from #75 on), and how often the invitation job runs, in seconds (see [Review invitation job](#review-invitation-job-wp5)) |
| `RETRY_MAX_ATTEMPTS`, `RETRY_BASE_DELAY_S`, `RETRY_POLL_S` | optional: how many failed attempts a message gets before it goes to the dead-letter table (5), the seconds before its first retry, doubled after each failure (30), and how often the retry loop looks for due messages, in seconds (10). With 5 and 2 a failing message is dead-lettered in about 2 minutes instead of 7.5, which is what a live demo needs (see [Retries and dead-letter queue](#retries-and-dead-letter-queue-wp4)) |

Without `USERS_URL`, `USERS_SERVICE_KEY`, `MAILTRAP_API_TOKEN` and `MAIL_FROM`, no invitation email is sent, and the rest of the API works. Without `GATEWAY_URL`, every request that needs a login answers `503 AUTH_UNAVAILABLE`. Render sets `RENDER_EXTERNAL_URL` itself. `NEON_BRANCH` and `NEON_BRANCH_ID` (from `neon env pull`) aren't needed. `PYTHON_VERSION` is optional, because `.python-version` already says 3.14.

- **Deploys.** GitHub Actions deploys every merge into `main`, after the tests and migrations pass (see [Deploy on merge](#deploy-on-merge)).
- **Keep-alive.** Render spins a free service down after 15 minutes without requests, and waking it takes about a minute, longer than G4's Gateway waits. Render sets `RENDER_EXTERNAL_URL`, and with it the API requests its own `/health` every 10 minutes (`keepalive.py`), so it never goes idle.
- **Docs.** `/docs`, `/redoc` and `/openapi.json` ask for `DOCS_USERNAME` / `DOCS_PASSWORD` when `DOCS_PASSWORD` is set (HTTP Basic: the browser shows a login prompt). Locally they are open.

## Deploy on merge

Every merge into `main` runs `.github/workflows/deploy.yml`, one step after the other, each only if the previous one passed:

1. **CI** (`test.yml`): lint, tests with coverage, the Docker image and stack, the secret scan.
2. **Migrations** (`migrate.yml`) on the `production` and `dev` databases.
3. **Deploy:** it calls Render's deploy hook with the commit (`ref`), so Render deploys exactly that commit. Render answers at once and builds in the background, so follow the build in the service's Events on Render.

A red build never reaches production, and production's database is migrated before the new code starts. To deploy `main` again, run the Deploy workflow by hand from the Actions tab. Render's own auto-deploy is off: calling the hook with a commit turns it off.

## Migrations

`.github/workflows/migrate.yml` runs `alembic upgrade head` on the `production` and `dev` databases, after the tests of every merge into `main` (and by hand from the Actions tab). Re-running is safe: a database that is already up to date is left alone. A failure on `dev` doesn't fail the run, because `dev` is often ahead of `main` (we migrate it from feature branches). Migrations reach production before the new code does, so keep them backwards compatible: the old code keeps running on the new schema until the deploy finishes (add columns as nullable, drop things in a later PR).

## CI

`.github/workflows/test.yml` runs on every push to any branch and on every pull request, and again after each merge into `main`, as the first step of the Deploy workflow. Its four jobs run in parallel and need no secrets:

| Job | What it checks |
|---|---|
| Lint | `ruff check` and `ruff format --check` (`make lint`) |
| Tests and coverage | `alembic upgrade head` on an empty Postgres 18 service container, then `pytest` with coverage of `review_service`; under 50% fails the job (`make coverage` locally). `coverage.xml` and `junit.xml` are kept as the run's artifacts |
| Docker | builds the `Dockerfile`'s image, starts the whole `compose.yaml` stack and checks the API answers `/health` |
| Secret scan | gitleaks over the whole git history |

Because the tests get their own empty database, a PR that adds a migration no longer needs it applied to Neon dev first: CI applies every migration from scratch.

## CI setup (once, needs admin on the repo)

The migrations read `DATABASE_URL` and `DATABASE_URL_UNPOOLED` (the tests don't: CI gives them their own Postgres). The repository secrets hold the dev database's (used by the dev migration), and the `production` environment overrides them with production's. The deploy reads `RENDER_DEPLOY_HOOK_URL` from the `production` environment: the deploy hook in the service's Settings on Render.

```sh
gh secret set -f .env.dev                    # repository secrets: dev
gh api -X PUT repos/FEUP-DevOps-26-27/Group-1/environments/production
gh secret set -f .env.prod --env production  # production environment: prod
gh secret set RENDER_DEPLOY_HOOK_URL --env production   # paste the deploy hook when asked
```

## Least-privilege database user (WP6)

The API never needs to change the schema, so it doesn't connect as the database owner. Migration `0005` creates the role `reviews_app` (no login) with only `SELECT`, `INSERT`, `UPDATE` and `DELETE` on our tables and their sequences (also on tables later migrations add), and nothing on `alembic_version`. The API logs in as a role that is a member of `reviews_app`; only the migrations use the owner:

| Variable | Connects as | Used by |
|---|---|---|
| `DATABASE_URL` | the API's login role (member of `reviews_app`) | the API and the consumer |
| `DATABASE_URL_UNPOOLED` | the owner | `alembic upgrade head` (migrate.yml, `make migrate`, compose's `migrate`) |

In `docker compose`, `migrate` runs `scripts/db_app_user.py` after the migrations, which makes the login role `reviews_api`, and the `api` container connects with it. `tests/test_db_privileges.py` checks that `reviews_app` can read and write rows but can't `DROP`, `ALTER`, `TRUNCATE` or `CREATE` tables. `make local` and `make dev` still connect as the owner, for convenience.

**On Neon (production and dev), once, by someone with access:** migration `0005` already creates `reviews_app` there when migrate.yml runs after the merge. Then:

1. In the Neon console's SQL editor, on the branch, as `neondb_owner`, run `CREATE ROLE reviews_api LOGIN PASSWORD '<password>';` and then `GRANT reviews_app TO reviews_api;`. Don't use the console's "Create role" button: Neon adds those roles to `neon_superuser`, which can write every table and create roles. A hex password (`openssl rand -hex 24`) needs no escaping in the URL.
2. On Render, set `DATABASE_URL` to that role's pooled connection string. Keep `DATABASE_URL_UNPOOLED` (owner) only in GitHub's secrets for migrate.yml; the API on Render doesn't need it, so it can hold the same value as `DATABASE_URL`.
3. Check `/health` and a review write.

## Retries and dead-letter queue (WP4)

When a consumer fails to handle a message (the database is down, say), `dlq.capture_failure` stores it in `message_retries` and the consumer acks it. This covers every message the service consumes: G2's `EventCompleted` and `EventCancelled`, and G3's `TicketsIssued` and `TicketsCancelled`. A retry loop next to the consumer, in the API process, then runs it again through the handler of its type (`routing.py`), waiting 30 s after the 1st failed attempt, then 1 min, 2 min and 4 min. After the 5th failed attempt the message moves to `dead_letter_messages` with reason `MAX_RETRIES`. If the failure cannot be stored either, because the database is still down, the consumer hands the message back to the broker. The logic is in `src/review_service/dlq.py`, and both consumers call it through `on_failure` in `consumer/rabbitmq.py`.

The timing comes from three optional variables (see `.env.example`): `RETRY_MAX_ATTEMPTS` (default 5), `RETRY_BASE_DELAY_S` (30, doubled after each failure) and `RETRY_POLL_S` (10). To watch a message go through all five attempts into the dead-letter queue in about 30 seconds, start the consumer with a short delay and publish a message the handler always fails on (its completion date overflows when the 2 h invitation delay is added):

```sh
RETRY_BASE_DELAY_S=2 RETRY_POLL_S=1 make local     # terminal 1: the API, with the consumer and the retry loop
make poison ENV=local                              # terminal 2
```

With the API in Docker (`make stack`), `compose.yaml` passes the same variables from the shell to the container:

```sh
RETRY_BASE_DELAY_S=2 RETRY_POLL_S=1 docker compose up -d api   # recreates only the API, with the short delay
make poison ENV=local
docker compose up -d api                                       # back to the defaults
```

Handling is idempotent (`processed_messages`), so retrying or replaying a message that was already applied is skipped as a `DUPLICATE`.

**In production.** `make publish` publishes as G2 into G2's exchange, which other groups consume too, so it only runs locally. `make inject` publishes as us instead, straight into our own queue, so it also works on G4's real broker:

1. It binds the queue to a private exchange, `g1.test`. G4 lets each group create exchanges with its own prefix and bind its own queues to them, and no other group can read them.
2. It publishes one message there.
3. It removes the binding, and with it the exchange.

Only our consumer sees the message, and none of these adds an Event or a review:

```sh
make inject ENV=prod type=malformed           # broken JSON: IGNORED, rejected to g1.events.dlq (the script prints its count)
make inject ENV=prod type=invalid             # JSON that breaks G2's contract: the same
make inject ENV=prod type=duplicate msg=<id>  # a messageId already processed (from a "PROCESSED ..." log line): DUPLICATE
make inject ENV=prod type=poison              # fails every time: 5 attempts (30 s, 1, 2, 4 min), then dead-lettered
```

Each prints the messageId to search Render's logs for. Production's `/metrics` counts the outcomes (`broker_messages_total{outcome=...}`). The poison message shows up in `GET /api/v1/admin/dead-letters` as an admin once it's dead-lettered (`MAX_RETRIES`), about 7.5 minutes later, and `POST .../discard` closes it. `ENV=local` and `ENV=dev` do the same against the local broker and the dev queue.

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

## Observability (WP6)

Three signals, all in `src/review_service/observability/`, and in the Docker stack (`make stack`) a UI for each:

| Signal | What | Where to look (`make stack`) |
|---|---|---|
| Metrics | `GET /metrics` in Prometheus' format: `http_requests_total`, `http_request_errors_total` (4xx and 5xx) and the `http_request_duration_seconds` histogram, each by method, route template and status; `http_requests_in_progress`; `broker_consumer_connected` and `broker_messages_total` by outcome; Python's process metrics | Prometheus scrapes it every 5 s: http://localhost:9090. Grafana's dashboard **G1 Review & Rating Service** (`observability/grafana/dashboards/review-service.json`, provisioned): request rate, 5xx and 4xx error rate, p50/p95/p99 latency per route, broker state and messages: http://localhost:3000 (no login to view; `admin` / `GRAFANA_ADMIN_PASSWORD`, default `admin`, to edit) |
| Logs | one JSON object per line on stderr, with `timestamp`, `level`, `logger`, `message`, the request's `request_id` and, inside a request, its `trace_id` and `span_id`. One access line per request (`review_service.access`) with method, route, status and duration. `LOG_FORMAT=text` for the terminal (`config/local.env`, `config/dev.env`) | `make logs`, or Render's Logs in production |
| Traces | OpenTelemetry spans for each request (FastAPI), SQL query (SQLAlchemy) and call to Tickets (httpx, which passes the trace on to G3 in `traceparent`), and for each broker message: its span continues G2's trace from the message's `traceparent` header, so one trace shows the Event ending at G2 and us storing it. Exported over OTLP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. `make publish ENV=local` sends a `traceparent` like G2 and prints its trace ID | Jaeger: http://localhost:16686, service `review-service` |

**Request ID.** Every response carries `X-Request-ID`: the caller's (e.g. the Gateway's) if it sends a plain one, otherwise a new one. It is in every log line of that request, so a user's error report leads to its log lines, and their `trace_id` to the trace in Jaeger.

**Health.** `GET /health` checks the database (`503` if it is down) and, when this process runs the consumer, reports the broker as `checks.broker`. A broker outage leaves `/health` at `200`: the API still serves every request and the consumer reconnects by itself, so the instance must not be restarted for it.

To see the dashboard move, with `make stack` running:

```sh
make traffic                 # a minute of mixed requests (reads, 404s, 401s, 400s) at ~10 req/s
make traffic seconds=300 rate=30
```

**Production in the same dashboard.** Prometheus also scrapes production on Render (`https://reviews-service-fhmv.onrender.com/metrics`, every 15 s, `env=prod`), so what the frontend does through G4's Gateway shows up too: pick it in the dashboard's **Environment** selector (`local` by default). That target is down until a build with `/metrics` is deployed to Render.

`/metrics` and `/health` are not routed by G4's Gateway and are left out of the OpenAPI document. On Render `/metrics` is public, like `/health`: it holds counts and timings only, no data.

## Who attended an Event (WP5)

G3 doesn't check tickets at the door, so whoever holds a valid ticket when the Event ends attended it, as far as anyone can tell (G3's own proposal). G3 announces every ticket it issues or cancels on its exchange, `ticketing.events`, and a second consumer in the API (`ticket_holders/`, started by `main.py` next to WP3's) keeps them in `ticket_holders`, one row per ticket:

- `TicketsIssued` adds its tickets as `VALID`.
- `TicketsCancelled` marks its tickets `RETURNED` (given back) or `EVENT_CANCELLED`.

`ticket_holders.handler.attendees(session, eventId)` gives the users who hold a valid ticket for an Event, each once: the review invitation job (#29) invites them. Applying a message twice, or the two in either order, ends the same way, so redeliveries and G3's republished messages change nothing. The contract is in `src/review_service/ticket_holders/messages.py`.

It uses WP3's adapter and G4's rules (`consumer/rabbitmq.py`): our durable queue `TICKETS_QUEUE` (`g1.tickets`; `g1.tickets.dev` in `config/dev.env`) is bound to `TICKETS_EXCHANGE` (`ticketing.events`) for both types, and dead-letters invalid messages to `g1.tickets.dlq`. A message that fails, say while the database is down, gets WP4's retries and dead-letter queue (see above). Same `BROKER_URL` and `CONSUMER_ENABLED` as WP3's consumer. RabbitMQ drops messages no queue is bound for, so tickets sold before the queue first existed are missing: in production the API must have started once before G3 sells tickets.

Locally, the broker in `compose.yaml` has G3's user and exchange, as on G4's platform. With `make local` running (it starts the consumer), publish as G3 would and list the attendees:

```sh
uv run --env-file config/local.env python scripts/ticket_holders.py issued --event <eventId> --user <userId> --count 2
uv run --env-file config/local.env python scripts/ticket_holders.py cancelled --event <eventId> --user <userId> --ticket <ticketId>
uv run --env-file config/local.env python scripts/ticket_holders.py attendees --event <eventId>
```

## Review invitation emails (WP5)

Attendees get one email inviting them to review the Event (FR6), sent in two steps (`clients/notifications.py`):

1. G4's Users service gives the attendee's name and email address: `GET $USERS_URL/users/{userId}` with `X-Service-Key: $USERS_SERVICE_KEY` (`clients/users.py`). `USERS_URL` is G4's direct Users URL for service-to-service lookups, not the Gateway. The address is fetched again for every email and never stored or logged. A user G4 no longer has (`404 user not found`) raises `NoSuchUser`, so that invitation can be skipped.
2. Mailtrap sends a plain-text email with the review link the caller gives, through its HTTPS API (`clients/email.py`): Render's free tier blocks SMTP. With `MAILTRAP_SANDBOX_ID` set, the email lands in that Mailtrap Sandbox and isn't delivered; unset, Mailtrap's Email Sending delivers it, from a `MAIL_FROM` on a domain verified in Mailtrap. A Mailtrap account lives in one region, chosen when it is created (EU is preselected when signing up from an EU country), and its token only works with that region's hosts: `MAILTRAP_REGION` is `eu` by default, `global` for an account in the global region.

Any other failure (G4 or Mailtrap down, too slow, refusing, or not configured) raises `NotificationsUnavailable`, so the caller can try again later.

Locally, `make up` starts a G4 Users stand-in on :8082, where G4's local platform has its direct Users URL, with a fixed key, `local-dev-service-key`: every user is "Demo User", `user-<userId>@dcn.local`, except `00000000-0000-0000-0000-000000000404`, deleted. The Mailtrap token is secret, so it comes from the shell (or, for `docker compose`, a git-ignored `.env`). To send one by hand into our Sandbox:

```sh
make up
MAILTRAP_API_TOKEN=... MAILTRAP_SANDBOX_ID=... uv run --env-file config/local.env python scripts/send_invitation.py 6b0f6a5e-2c1d-4e8b-9a37-5d2f1c0b7e41
```

With G4's local platform instead (its `users-direct` on :8082), set `USERS_SERVICE_KEY` to the `SERVICE_KEY` in its `dcn_architecture/.env`, register a user through its Gateway (`POST /users/register`) and pass that user's id: the email carries the address G4 holds.

In production, set in Render: `USERS_URL` (G4's direct Users URL, as in `config/dev.env`), `USERS_SERVICE_KEY` (sent privately by G4), `MAILTRAP_API_TOKEN`, `MAIL_FROM`, `MAILTRAP_REGION=global` if the Mailtrap account isn't in the EU region and, to keep the emails in the Sandbox, `MAILTRAP_SANDBOX_ID`. Unset, no email is sent and the rest of the API is unaffected.

## Review invitation job (WP5)

A job in the API process (`invitations.py`, started by `main.py`) invites the attendees of each ended Event to review it (report Flow C): a run when the API starts, then one every `INVITATIONS_INTERVAL_S` (10 minutes). Each run:

1. **Invites.** For each `ENDED` Event whose invite time has come (`invite_after`, `INVITATIONS_DELAY_MIN` after it ended: 120 minutes, 2 h, by default) and whose invitations aren't done, every attendee (a valid ticket in `ticket_holders`) except the Event's promoter gets a `PENDING` row in `review_invitations`, and the Event is marked `invites_done`, in one transaction. Cancelled Events are never picked up.
2. **Sends.** Each `PENDING` invitation is emailed, with a link to review the Event (`REVIEW_LINK`, `{eventId}` replaced), and marked `SENT`. It is `SKIPPED` instead if the attendee reviewed the Event first, the Event was cancelled since, or G4 no longer has the user. A failed email stays `PENDING` and is tried again on the next run, 3 times in all; then it is `SKIPPED` too.

Nobody is emailed more than `INVITATIONS_MAX_AGE_DAYS` (7) days after an Event's invite time. An Event the job finds later than that, say because it was off, is marked done without invitations, and a `PENDING` invitation that old is `SKIPPED`: an invitation weeks after the Event would be odd.

The invite time is set when G2's `EventCompleted` is consumed, so a new `INVITATIONS_DELAY_MIN` applies to Events that end from then on. Both are set per environment, in Render for production: `INVITATIONS_DELAY_MIN=5` and `INVITATIONS_INTERVAL_S=60` email an attendee 5 to 6 minutes after the Event ends instead of 2 h 10 min.

Each attendee is emailed at most once per Event: the primary key `(event_id, user_id)` inserts them once however often the job runs, and an invitation stays locked while it is sent, so two instances never send the same one.

The job needs the email settings (`USERS_URL`, `USERS_SERVICE_KEY`, `MAILTRAP_API_TOKEN`, `MAIL_FROM`). Without them it doesn't start and logs which are missing; the Events wait and are invited once the settings are there, within the 7 days. `INVITATIONS_ENABLED=false` switches it off; the tests do. `REVIEW_LINK` opens the Event, with its review form, in G4's frontend: `http://localhost:5173/events?event={eventId}` locally, `https://d1ttfjw3d5itsj.cloudfront.net/events?event={eventId}` in dev and production (set it in Render).

To run it now for one Event instead of waiting 2 hours, as at its invite time (so the 7-day limit doesn't apply), then print its invitations (run it again to retry the failed ones):

```sh
MAILTRAP_API_TOKEN=... MAILTRAP_SANDBOX_ID=... uv run --env-file config/local.env python scripts/invite_now.py <eventId>
```

## Circuit breakers (WP5)

The review invitations call two services for every email: G4's Users service, for the attendee's name and address, and Mailtrap, which sends it. Each call has one deadline for the whole of it (`USERS_TIMEOUT_S`, 5 s; `MAIL_TIMEOUT_S`, 10 s), and each service has a circuit breaker (`clients/breaker.py`, used by `clients/users.py` and `clients/email.py`):

- **Closed:** calls go through. Every failure counts: a timeout, a connection error, a 5xx or 429 answer, our key or token refused. G4's 404 for a user it doesn't have and Mailtrap refusing one email (400, 422) don't: the service answered, so it works.
- **Open:** after `CIRCUIT_FAILURE_THRESHOLD` (3) failures in a row, calls fail at once for `CIRCUIT_OPEN_S` (60 s), without touching the network. The invitation job stops its run: the invitations stay `PENDING` with no attempt used, and wait for the next run.
- **Half-open:** after those 60 s, one trial call goes through. If it works the circuit closes; if not, it opens for another 60 s.

Without it, while G4's Users service or Mailtrap is down or too slow, every invitation waits for its deadline (a run with 500 pending invitations, up to 40 minutes) and uses one of its 3 attempts, so an outage longer than 3 runs (30 minutes) gives up on every pending invitation. With it, an outage costs 3 attempts when it starts and then one trial call per run.

Why these settings: only failures of the whole service count, and a run's calls are seconds apart, so 3 in a row means the service is down rather than a blip, and each failure before the circuit opens costs an invitation an attempt, so the number is kept low. 60 s is shorter than the job's 10-minute interval, so every run starts with one trial call: the first run after the service is back sends everything. G4's Users service answers in about 1.3 s; 5 s leaves room for a slow start of its function.

Each instance has its own breakers, in memory. Their state is on `/metrics` once the job runs: `circuit_breaker_state{dependency="g4_users"}` and `{dependency="mailtrap"}`, 0 closed, 1 open, 2 half-open.

### Demo

`scripts/demo_breaker.py` runs the job for one Event every 15 s, as at its invite time (the API waits 2 h after an Event ends, then runs every 10 minutes), with the API's clients and breakers, and prints what each run did, the circuits' states and the invitations' attempts. The emails land in our Mailtrap Sandbox.

```sh
make local                                   # terminal 1: the Docker services and the API, consuming G2's and G3's messages

# terminal 2: an Event that ended, with 5 attendees
E=$(uuidgen)
make publish ENV=local type=completed event=$E
for i in 1 2 3 4 5; do uv run --env-file config/local.env python scripts/ticket_holders.py issued --event $E --user $(uuidgen); done

docker compose stop users                    # G4's Users service goes down
MAILTRAP_API_TOKEN=... MAILTRAP_SANDBOX_ID=... uv run --env-file config/local.env python scripts/demo_breaker.py $E
```

Run 1: 3 invitations fail (attempt 1 of 3), the G4 Users circuit opens and the other 2 wait with no attempt used. The next runs call nobody and use no attempt. Then, in terminal 2:

```sh
docker compose start users                   # it's back: within 60 s the trial call closes the circuit and all 5 are sent
```

To slow it down past its deadline instead of stopping it, set and then remove a delay on its answers (WireMock's admin API):

```sh
curl -X POST localhost:8082/__admin/settings -H 'Content-Type: application/json' -d '{"fixedDelay": 8000}'
curl -X POST localhost:8082/__admin/settings -H 'Content-Type: application/json' -d '{"fixedDelay": 0}'
```

With G4's own platform (`make integration`), its `users-direct` service answers on the same :8082: stop and start that one instead, with attendees registered there (`POST /users/register` through its Gateway). `CIRCUIT_OPEN_S=20` makes the wait for the trial call shorter.

## API docs

With `make local` or `make dev` running, Swagger UI is at http://127.0.0.1:8000/docs (try requests from the browser) and ReDoc at http://127.0.0.1:8000/redoc.

The OpenAPI document is committed as `openapi.json`. After changing the API, run `make openapi`: a test fails while the file is out of date.
