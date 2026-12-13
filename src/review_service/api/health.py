import logging

from fastapi import APIRouter, Response, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from review_service.consumer.service import broker_status
from review_service.db import engine
from review_service.schemas import Health

router = APIRouter(tags=["ops"])
log = logging.getLogger(__name__)


@router.get("/health", responses={503: {"model": Health, "description": "Database is down"}})
async def health(response: Response) -> Health:
    """Liveness/readiness probe for the orchestrator. Not exposed through the Gateway.

    `status` follows the database only: without the broker the API still serves every request
    (the consumer reconnects by itself), so a broker outage shows as `checks.broker: DOWN` with a
    200, and doesn't get the instance restarted. `broker` is there only when this process runs
    the consumer.
    """
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        db = "UP"
    except SQLAlchemyError:
        log.exception("Database health check failed")
        db = "DOWN"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    checks = {"db": db}
    if broker := broker_status():
        checks["broker"] = broker
    return Health(status=db, checks=checks)
