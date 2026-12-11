# ENV picks the configuration, config/$(ENV).env (committed, no secrets):
#   local  everything on this machine: Postgres, RabbitMQ and a fake Tickets from compose.yaml
#   dev    the Neon dev branch (the default); its credentials are in .env.dev, from `make setup`
#   prod   the Neon production branch, only for deliberate one-off commands like `make psql
#          ENV=prod`. The app itself runs where it's deployed, never from here.
ENV ?= dev
BRANCH := $(if $(filter prod,$(ENV)),production,dev)
RUN := uv run --env-file config/$(ENV).env $(if $(filter local,$(ENV)),,--env-file .env.$(ENV))
NOT_PROD = $(if $(filter prod,$(ENV)),$(error Not with ENV=prod: production runs where it's deployed))

.DEFAULT_GOAL := help
.PHONY: help setup dev local up down api run consume publish demo-reads migrate migration downgrade psql \
	reset-dev test lint format openapi clean

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

setup: ## Install deps and pull both Neon branches' env files (needs `neon login`)
	uv sync
	neon env pull -s postgres --branch production --file .env.prod
	neon env pull -s postgres --branch dev --file .env.dev

dev: ## Run the API (:8000, reload) and the consumer on the Neon dev branch
	docker compose up -d --wait rabbitmq tickets
	$(MAKE) --no-print-directory -j2 api consume ENV=dev

local: up ## Run the API (:8000, reload) and the consumer with everything on this machine
	$(MAKE) --no-print-directory -j2 api consume ENV=local

up: ## Start the Docker services (Postgres, RabbitMQ, fake Tickets) and migrate the local Postgres
	docker compose up -d --wait
	$(MAKE) --no-print-directory migrate ENV=local

down: ## Stop the Docker services (local data, queues and messages are discarded)
	docker compose down --volumes

api: ## Run only the API with auto-reload on :8000
	$(NOT_PROD)$(RUN) fastapi dev

run: ## Run only the API in production mode
	$(NOT_PROD)$(RUN) fastapi run

consume: ## Run only the broker consumer (G2's EventCompleted/EventCancelled -> reviewable_events)
	$(NOT_PROD)$(RUN) python -m review_service.consumer

publish: ## Publish a sample G2 message: make publish type=completed|cancelled|invalid [event= place= promoter= msg=]
	$(RUN) python scripts/publish.py $(or $(type),completed) $(if $(event),--event $(event)) \
		$(if $(place),--place $(place)) $(if $(msg),--msg $(msg)) $(if $(promoter),--promoter $(promoter))

demo-reads: ## Resilience demo: stop the fake Tickets and show the reads still work (needs `make local`)
	uv run --env-file config/local.env python scripts/demo_reads.py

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
