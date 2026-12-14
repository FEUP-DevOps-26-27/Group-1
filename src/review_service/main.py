import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from review_service import invitations, keepalive, observability, openapi
from review_service.api import router
from review_service.clients.notifications import close_notifications
from review_service.clients.tickets import close_tickets_client
from review_service.config import settings
from review_service.consumer import service as consumer
from review_service.db import engine
from review_service.docs import add_docs
from review_service.errors import install_error_handlers
from review_service.ticket_holders import service as ticket_holders

# Before uvicorn logs anything more: it has set up its own logging by the time it imports us.
observability.configure_logging(settings.log_format, settings.log_level)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Background tasks of the API process: the broker consumer with WP4's retry loop, the
    # consumer of G3's tickets and the review invitation job (WP5) and, on Render, the keep-alive.
    tasks = [*consumer.start(), *ticket_holders.start(), *invitations.start(), *keepalive.start()]
    yield
    for task in tasks:
        task.cancel()  # a message being handled isn't acked, so the broker delivers it again
    await asyncio.gather(*tasks, return_exceptions=True)
    await close_tickets_client()
    await close_notifications()
    await engine.dispose()
    observability.shutdown_tracing()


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
observability.install(app)
observability.configure_tracing(app, engine)
