"""/docs (Swagger UI), /redoc and /openapi.json.

With DOCS_PASSWORD set (production) they ask for DOCS_USERNAME and DOCS_PASSWORD (HTTP Basic, so
the browser shows a login prompt); without it (local, dev) they are open. The API itself is not
affected.
"""

from secrets import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, status
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from review_service.config import settings

_basic = HTTPBasic(auto_error=False)


def require_docs_login(
    credentials: Annotated[HTTPBasicCredentials | None, Depends(_basic)],
) -> None:
    password = settings.docs_password
    if not password:
        return
    if credentials is None or not (
        # Compare both, always, in constant time: the answer doesn't tell which one was wrong.
        compare_digest(credentials.username.encode(), settings.docs_username.encode())
        & compare_digest(credentials.password.encode(), password.encode())
    ):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Log in to see the API docs",
            headers={"WWW-Authenticate": 'Basic realm="API docs"'},
        )


def add_docs(app: FastAPI) -> None:
    """Serve the docs on `app`, which must be created with docs_url, redoc_url and openapi_url
    set to None so FastAPI doesn't add its own, unprotected ones."""
    router = APIRouter(include_in_schema=False, dependencies=[Depends(require_docs_login)])

    @router.get("/openapi.json")
    async def openapi() -> JSONResponse:
        return JSONResponse(app.openapi())

    @router.get("/docs")
    async def swagger_ui() -> HTMLResponse:
        return get_swagger_ui_html(
            openapi_url="/openapi.json",
            title=f"{app.title} - Swagger UI",
            swagger_ui_parameters=app.swagger_ui_parameters,
        )

    @router.get("/redoc")
    async def redoc() -> HTMLResponse:
        return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} - ReDoc")

    app.include_router(router)
