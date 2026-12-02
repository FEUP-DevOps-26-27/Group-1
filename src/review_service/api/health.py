import logging

from fastapi import APIRouter, Response, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from review_service.db import engine
from review_service.schemas import Health

router = APIRouter(tags=["ops"])
log = logging.getLogger(__name__)


@router.get("/health", responses={503: {"model": Health, "description": "Database is down"}})
async def health(response: Response) -> Health:
    """Liveness/readiness probe for the orchestrator. Not exposed through the Gateway."""
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        db = "UP"
    except SQLAlchemyError:
        log.exception("Database health check failed")
        db = "DOWN"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return Health(status=db, checks={"db": db})
