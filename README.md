# Review & Rating Service (G1)

FastAPI service for reviews and aggregate ratings of Events and Venues. Postgres lives on Neon, with two branches: `production` and `dev`.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and the Neon CLI (`npm i -g neon`).

```sh
neon login
make setup          # install deps + pull .env.dev / .env.prod from Neon
make migrate        # apply migrations to dev (ENV=prod for production)
make dev            # http://127.0.0.1:8000/docs
```

Every target runs against the `dev` branch unless you pass `ENV=prod`. Run `make` to list targets.

## Broker consumer (WP3)

A separate worker (`make consume`, i.e. `python -m review_service.consumer`) consumes G2's `EventCompleted` and `EventCancelled` from G4's RabbitMQ into `reviewable_events`. It skips repeats by `messageId` (`processed_messages`) and acks a message only after the database commit. The message contract lives in `src/review_service/consumer/messages.py`.

`BROKER_URL` is G4's broker (RabbitMQ 3.13 on Amazon MQ, TLS only: `amqps://USER:PASSWORD@HOST:5671/`), which G4 sends each group privately. Until we have it, it stays unset: the worker then logs an error and exits. In dev the Makefile points it at a local RabbitMQ. RabbitMQ drops messages that match no queue, so in production the worker must have started once (declaring and binding our `reviews` queue) before G2 publishes anything.

Try it against the Neon dev branch:

```sh
make broker                                   # local RabbitMQ, UI on http://localhost:15672 (guest/guest)
make consume                                  # terminal 1: the worker
make publish type=completed                   # terminal 2: an Event ends → PROCESSED → ENDED
make publish type=completed msg=<messageId>   # same messageId again → DUPLICATE
make publish type=cancelled event=<eventId>   # → CANCELLED
make publish type=invalid                     # → IGNORED (logged)
make publish type=completed promoter=<userId> # choose the promoter's userId
make broker-down                              # stop it (queues are discarded)
```

Stop the worker, publish, and the message waits in the `reviews` queue until you start it again. `make publish` refuses to send to any broker other than localhost. To see the rows, run `make psql`:

```sql
SELECT * FROM reviewable_events ORDER BY changed_at DESC LIMIT 5;
SELECT * FROM processed_messages ORDER BY processed_at DESC LIMIT 5;
```
