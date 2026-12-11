from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from review_service import openapi
from review_service.api import router
from review_service.clients.tickets import close_tickets_client
from review_service.db import engine
from review_service.errors import install_error_handlers


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await close_tickets_client()
    await engine.dispose()


app = FastAPI(
    title="Review & Rating Service",
    summary="G1 · Reviews and aggregate ratings of Events and Venues",
    description=openapi.DESCRIPTION,
    version="0.1.0",
    openapi_tags=openapi.TAGS,
    swagger_ui_parameters=openapi.SWAGGER_UI,
    lifespan=lifespan,
)
app.include_router(router)
install_error_handlers(app)
openapi.use_problem_responses(app)
