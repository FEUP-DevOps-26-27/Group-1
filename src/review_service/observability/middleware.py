"""One middleware for every request: its request ID, its metrics and its access log line."""

import logging
import re
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from starlette.middleware.base import RequestResponseEndpoint

from review_service.observability import metrics
from review_service.observability.logs import request_id_var

log = logging.getLogger("review_service.access")

REQUEST_ID_HEADER = "X-Request-ID"
# G4's Gateway sends its own ID as X-Correlation-ID: we use it as the request ID, so one value
# follows a request through the Gateway's logs and ours, and we send it back under both names.
CORRELATION_ID_HEADER = "X-Correlation-ID"
# A caller's (e.g. the Gateway's) request ID is kept only if it is short and plain, so it can't
# forge log lines; otherwise we make our own.
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
# Polled all the time; counted in the metrics but not logged.
_QUIET = {"/health", "/metrics"}


def _route(request: Request) -> str:
    """The matched route's template, so /reviews/1 and /reviews/2 are one series."""
    route = request.scope.get("route")
    return getattr(route, "path", None) or "unmatched"


async def observe(request: Request, call_next: RequestResponseEndpoint) -> Response:
    given = request.headers.get(REQUEST_ID_HEADER) or request.headers.get(CORRELATION_ID_HEADER, "")
    request_id = given if _VALID_REQUEST_ID.fullmatch(given) else uuid4().hex
    token = request_id_var.set(request_id)
    metrics.IN_PROGRESS.inc()
    start = perf_counter()
    status = 500  # if the app raises, the client gets a 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers[REQUEST_ID_HEADER] = request_id
        response.headers[CORRELATION_ID_HEADER] = request_id
        return response
    finally:
        seconds = perf_counter() - start
        metrics.IN_PROGRESS.dec()
        route = _route(request)
        if route != "/metrics":
            metrics.observe_request(request.method, route, status, seconds)
        if route not in _QUIET:
            log.log(
                logging.WARNING if status >= 500 else logging.INFO,
                "%s %s %s %.1f ms",
                request.method,
                request.url.path,
                status,
                seconds * 1000,
                extra={
                    "http": {
                        "method": request.method,
                        "route": route,
                        "path": request.url.path,
                        "status": status,
                        "duration_ms": round(seconds * 1000, 1),
                    }
                },
            )
        request_id_var.reset(token)


def install(app: FastAPI) -> None:
    app.middleware("http")(observe)
    app.include_router(metrics.router)
