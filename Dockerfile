# The API image (the broker consumer runs inside it). compose.yaml also uses it for the one-shot
# `migrate` and `gateway-keys` services. Two stages: uv builds the virtualenv, and only the venv
# and the files needed at runtime reach the final image, which runs as a non-root user.
#
#   docker build -t review-service .
#   docker run --env-file .env.dev -p 8000:8000 review-service

FROM python:3.14-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /bin/uv
# Compiled bytecode starts faster; copy (not hardlink) out of the cache mount; use the image's
# Python, never a downloaded one.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
WORKDIR /app

# Dependencies first, in their own layer: rebuilt only when uv.lock or pyproject.toml change.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-project

# Then our own package, installed into the venv (not editable, so src/ isn't needed at runtime).
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable


FROM python:3.14-slim

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --home-dir /app app

WORKDIR /app
COPY --from=build --chown=app:app /app/.venv ./.venv
# pyproject.toml holds the `fastapi run` entrypoint and Alembic's config.
COPY --chown=app:app pyproject.toml ./
COPY --chown=app:app migrations ./migrations
COPY --chown=app:app scripts ./scripts

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8000

USER app
EXPOSE 8000

# /health checks the database. The slim image has no curl, so Python asks.
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '8000')}/health\", timeout=4)"]

# Render (and most platforms) set PORT; locally it is 8000. `exec` makes uvicorn PID 1, so it gets
# SIGTERM and shuts down cleanly.
CMD ["sh", "-c", "exec fastapi run --host 0.0.0.0 --port ${PORT:-8000}"]
