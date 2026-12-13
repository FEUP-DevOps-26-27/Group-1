import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from review_service import invitations, keepalive, openapi
from review_service.api import router
from review_service.clients.notifications import close_notifications_client
from review_service.clients.tickets import close_tickets_client
from review_service.consumer import service as consumer
from review_service.db import engine
from review_service.docs import add_docs
from review_service.errors import install_error_handlers


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Our own INFO lines (the consumer's PROCESSED/DUPLICATE/IGNORED) next to uvicorn's, until
    # WP6's JSON logs replace this. A no-op if logging is already set up (e.g. by pytest).
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
    )
    # Background tasks of the API process: the broker consumer with WP4's retry loop, WP5's review
    # invitations and, on Render, the keep-alive.
    tasks = [*consumer.start(), *invitations.start(), *keepalive.start()]
    yield
    for task in tasks:
        # A message being handled isn't acked, so the broker delivers it again; an invitation
        # being sent is rolled back, so it stays PENDING for the next run.
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await close_tickets_client()
    await close_notifications_client()
    await engine.dispose()


app = FastAPI(
    title="Review & Rating Service",
    summary="G1 · Reviews and aggregate ratings of Events and Venues",
    description=openapi.DESCRIPTION,
    version="0.1.0",
    openapi_tags=openapi.TAGS,
    swagger_ui_parameters=openapi.SWAGGER_UI,
    lifespan=lifespan,
    # Served by add_docs instead, behind a password in production.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.include_router(router)
add_docs(app)
install_error_handlers(app)
openapi.use_problem_responses(app)
