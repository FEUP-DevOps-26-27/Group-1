from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from review_service.api import router
from review_service.clients.tickets import close_tickets_client
from review_service.db import engine
from review_service.errors import ApiError, api_error_handler


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await close_tickets_client()
    await engine.dispose()


app = FastAPI(
    title="Review & Rating Service",
    summary="G1 · Reviews and aggregate ratings of Events and Venues",
    version="0.1.0",
    lifespan=lifespan,
)
app.include_router(router)
app.add_exception_handler(ApiError, api_error_handler)


@app.exception_handler(NotImplementedError)
async def not_implemented(_: Request, __: NotImplementedError) -> JSONResponse:
    return JSONResponse(
        {"title": "Not implemented", "status": 501, "code": "NOT_IMPLEMENTED"},
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        media_type="application/problem+json",
    )
