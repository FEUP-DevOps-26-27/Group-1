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

## API docs

With `make dev` running:

- Swagger UI: http://127.0.0.1:8000/docs (try requests from the browser)
- ReDoc: http://127.0.0.1:8000/redoc
- The OpenAPI document is committed as `openapi.json`. After changing the API, run `make openapi`;
  a test fails while the file is out of date.
