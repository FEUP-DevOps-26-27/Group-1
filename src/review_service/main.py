import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from review_service import keepalive
from review_service.api import router
from review_service.clients.tickets import close_tickets_client
from review_service.consumer import service as consumer
from review_service.db import engine
from review_service.docs import add_docs
from review_service.errors import ApiError, api_error_handler


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Our own INFO lines (the consumer's PROCESSED/DUPLICATE/IGNORED) next to uvicorn's, until
    # WP6's JSON logs replace this. A no-op if logging is already set up (e.g. by pytest).
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
    )
    # Background tasks of the API process: the broker consumer and, on Render, the keep-alive.
    tasks = [task for task in (consumer.start(), keepalive.start()) if task is not None]
    yield
    for task in tasks:
        task.cancel()  # a message being handled isn't acked, so the broker delivers it again
    await asyncio.gather(*tasks, return_exceptions=True)
    await close_tickets_client()
    await engine.dispose()


app = FastAPI(
    title="Review & Rating Service",
    summary="G1 · Reviews and aggregate ratings of Events and Venues",
    version="0.1.0",
    lifespan=lifespan,
    # Served by add_docs instead, behind a password in production.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.include_router(router)
add_docs(app)
app.add_exception_handler(ApiError, api_error_handler)


@app.exception_handler(NotImplementedError)
async def not_implemented(_: Request, __: NotImplementedError) -> JSONResponse:
    return JSONResponse(
        {"title": "Not implemented", "status": 501, "code": "NOT_IMPLEMENTED"},
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        media_type="application/problem+json",
    )
