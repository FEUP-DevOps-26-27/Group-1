# Pick the Neon branch with ENV=dev (default) or ENV=prod, e.g. `make migrate ENV=prod`.
ENV ?= dev
BRANCH := $(if $(filter prod,$(ENV)),production,dev)
RUN := uv run --env-file .env.$(ENV)

# In dev the consumer uses the local RabbitMQ from compose.yaml (`make broker`). In prod BROKER_URL
# is G4's broker and stays unset until we have it (the consumer then logs an error and exits).
ifeq ($(ENV),dev)
export BROKER_URL ?= amqp://guest:guest@localhost:5672/
endif

.DEFAULT_GOAL := help
.PHONY: help setup dev run consume broker broker-down publish migrate migration downgrade psql \
	reset-dev test lint format openapi clean

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

setup: ## Install deps and pull both Neon branches' env files (needs `neon login`)
	uv sync
	neon env pull -s postgres --branch production --file .env.prod
	neon env pull -s postgres --branch dev --file .env.dev

dev: ## Run the API with auto-reload on :8000
	$(RUN) fastapi dev

run: ## Run the API in production mode
	$(RUN) fastapi run

consume: ## Run the broker consumer (G2's EventCompleted/EventCancelled -> reviewable_events)
	$(RUN) python -m review_service.consumer

broker: ## Start a local RabbitMQ (UI on http://localhost:15672, guest/guest)
	docker compose up -d --wait rabbitmq

broker-down: ## Stop the local RabbitMQ (its queues and messages are discarded)
	docker compose down

publish: ## Publish a sample G2 message: make publish type=completed|cancelled|invalid [event= place= promoter= msg=]
	$(RUN) python scripts/publish.py $(or $(type),completed) $(if $(event),--event $(event)) \
		$(if $(place),--place $(place)) $(if $(msg),--msg $(msg)) $(if $(promoter),--promoter $(promoter))

migrate: ## Apply pending migrations
	$(RUN) alembic upgrade head

migration: ## Autogenerate a migration: make migration m="add column x"
	$(RUN) alembic revision --autogenerate -m "$(m)"

downgrade: ## Revert the last migration
	$(RUN) alembic downgrade -1

psql: ## Open psql on the branch
	neon psql $(BRANCH)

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
