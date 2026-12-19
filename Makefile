# ENV picks the configuration, config/$(ENV).env (committed, no secrets):
#   local  everything on this machine: Postgres, RabbitMQ, a fake Tickets and a G4 Users stand-in,
#          from compose.yaml
#   dev    on this machine, against the Neon dev branch and the other groups' real services (the
#          default); the secrets are in .env.dev (`make setup` writes the Neon ones)
#   prod   the Neon production branch, only for deliberate one-off commands like `make psql
#          ENV=prod`. The app itself runs on Render, never from here.
ENV ?= dev
BRANCH := $(if $(filter prod,$(ENV)),production,dev)
RUN := uv run --env-file config/$(ENV).env $(if $(filter local,$(ENV)),,--env-file .env.$(ENV))
NOT_PROD = $(if $(filter prod,$(ENV)),$(error Not with ENV=prod: production runs where it's deployed))
# G4's repo, for `make integration` (../group4, or G4_REPO=<path>). Its local platform has a random
# password per broker user, in its dcn_architecture/.env: g4=1 makes `make publish` and `make poison`
# publish there, as G2, with G2's (`make publish ENV=local g4=1`).
G4_REPO ?= ../group4
G4_SECRETS := $(G4_REPO)/dcn_architecture/.env
G4_ENV = $(if $(g4),--env-file $(G4_SECRETS))

.DEFAULT_GOAL := help
.PHONY: help setup dev local up stack down reset-local logs integration integration-down api run consume publish poison inject demo-reads demo-rules demo token migrate migration \
	downgrade psql \
	reset-dev traffic test coverage lint format openapi clean

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

setup: ## Install deps and pull both Neon branches' env files (needs `neon login`)
	uv sync
	neon env pull -s postgres --branch production --file .env.prod
	neon env pull -s postgres --branch dev --file .env.dev

dev: ## Run the API (:8000, reload, consumer inside) on Neon dev and the real services
	$(MAKE) --no-print-directory api ENV=dev

local: up ## Run the API (:8000, reload, consumer inside) with everything on this machine
	$(MAKE) --no-print-directory api ENV=local

# The infrastructure only (not the API container): `make local` runs the API on the host instead.
INFRA := postgres rabbitmq tickets gateway users

up: ## Start the Docker services (Postgres, RabbitMQ, fakes of Tickets, Gateway and Users) and migrate the local Postgres
	uv run --env-file config/local.env python scripts/dev_token.py --keys-only
	docker compose up -d --wait $(INFRA)
	$(MAKE) --no-print-directory migrate ENV=local

stack: ## Build and start the whole subsystem in Docker, the API included (http://localhost:8000/docs)
	docker compose up -d --build --wait

down: ## Stop the Docker services (the local database and queues are kept in their volumes)
	docker compose down

reset-local: ## Stop the Docker services and delete their volumes (local data, queues and messages)
	docker compose down --volumes

logs: ## Follow the API container's logs (`make stack`)
	docker compose logs -f api

# Same host ports as `make stack`. The passwords come from G4's dcn_architecture/.env.
integration: ## Run G1 inside G4's local platform (their Gateway on :8080, ours on :8001); `make down` first
	@test -f $(G4_SECRETS) || { echo "No $(G4_SECRETS): run \`node dcn_architecture/scripts/init-secrets.mjs\` in $(G4_REPO) first."; exit 1; }
	G4_REPO=$(G4_REPO) docker compose -f compose.integration.yaml up -d --build --wait gateway g1-reviews

integration-down: ## Stop the G4 integration stack (its data is kept)
	G4_REPO=$(G4_REPO) docker compose -f compose.integration.yaml down

api: ## Run the API with auto-reload on :8000 (the broker consumer runs inside it)
	$(NOT_PROD)$(RUN) fastapi dev

run: ## Run the API in production mode (the broker consumer runs inside it)
	$(NOT_PROD)$(RUN) fastapi run

consume: ## Run a broker consumer in its own process (the API already runs one)
	$(NOT_PROD)$(RUN) python -m review_service.consumer

publish: ## Publish a sample G2 message: make publish type=completed|cancelled|invalid [event= place= promoter= msg=] [g4=1]
	$(RUN) $(G4_ENV) python scripts/publish.py $(or $(type),completed) $(if $(event),--event $(event)) \
		$(if $(place),--place $(place)) $(if $(msg),--msg $(msg)) $(if $(promoter),--promoter $(promoter))

poison: ## Publish a message the handler always fails on, to watch the retries and the dead-letter queue
	$(RUN) $(G4_ENV) python scripts/publish.py poison

# Straight into our own queue, through a private g1.test exchange, as us: safe on G4's real broker
# (ENV=prod reaches the consumer on Render), since no other group sees it. duplicate needs msg=.
inject: ## Send a test message to our own queue: make inject ENV=prod type=malformed|invalid|duplicate|poison [msg=<id>]
	$(RUN) python scripts/inject.py $(or $(type),malformed) $(if $(msg),--msg $(msg)) $(if $(event),--event $(event))

# docker=1: for the API container (`make stack`), which knows the Gateway as http://gateway:8080.
demo-reads: ## Resilience demo: stop the fake Tickets and show the reads still work: make demo-reads [docker=1]
	$(if $(docker),GATEWAY_URL=http://gateway:8080) uv run --env-file config/local.env python scripts/demo_reads.py

# Production, through G4's Gateway, as G4's demo accounts (their password: DEMO_PASSWORD in .env):
# only requests that must be refused. Each one's X-Request-ID starts with demo-rules- (Render's logs).
demo-rules: ## Who can't review, live: send production the requests our rules refuse: make demo-rules [reviewer=<email> reviewed=<eventId>]
	uv run $(if $(wildcard .env),--env-file .env) python scripts/demo_rules.py $(if $(reviewer),--reviewer $(reviewer)) $(if $(reviewed),--reviewed-event $(reviewed))

demo: demo-rules ## Short name for demo-rules

# docker=1: for the API container (`make stack`), which knows the Gateway as http://gateway:8080.
traffic: ## Send a mix of requests for a minute, to watch Grafana move: make traffic [seconds=60] [rate=10]
	uv run --env-file config/local.env python scripts/traffic.py \
		$(if $(seconds),--seconds $(seconds)) $(if $(rate),--rate $(rate))

token: ## Sign a login token for ENV=local: make token [roles=admin] [user=<uuid>] [docker=1]
	@$(if $(docker),GATEWAY_URL=http://gateway:8080) uv run --env-file config/local.env python scripts/dev_token.py \
		$(if $(roles),--roles $(roles)) $(if $(user),--user $(user))

migrate: ## Apply pending migrations
	$(RUN) alembic upgrade head

migration: ## Autogenerate a migration: make migration m="add column x"
	$(RUN) alembic revision --autogenerate -m "$(m)"

downgrade: ## Revert the last migration
	$(RUN) alembic downgrade -1

psql: ## Open psql on the database
ifeq ($(ENV),local)
	docker compose exec postgres psql -U postgres reviews
else
	neon psql $(BRANCH)
endif

reset-dev: ## Reset the dev branch to production's current data and schema
	neon branches reset dev --parent

test: ## Run the tests
	$(RUN) pytest

coverage: ## Run the tests with coverage; fails under 50%, like CI (htmlcov/index.html for details)
	$(RUN) pytest --cov=review_service --cov-report=term --cov-report=html --cov-fail-under=50

lint: ## Check lint and formatting
	uv run ruff check .
	uv run ruff format --check .

format: ## Fix lint and formatting
	uv run ruff check --fix .
	uv run ruff format .

openapi: ## Export the OpenAPI spec to openapi.json
	$(RUN) python -c "import json; from review_service.main import app; print(json.dumps(app.openapi(), indent=2))" > openapi.json

clean: ## Remove caches
	rm -rf .ruff_cache .pytest_cache
	find . -name __pycache__ -type d -prune -not -path './.venv/*' -exec rm -rf {} +
