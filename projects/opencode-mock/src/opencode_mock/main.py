"""Application factory and module-level app for the OpenCode API mock."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .config import Settings
from .errors import ApiError, invalid_request_error
from .routes import admin_router, router
from .state import MockState


def create_app(
    settings: Settings | None = None,
    *,
    enable_admin: bool | None = None,
) -> FastAPI:
    resolved = settings if settings is not None else Settings.from_env()
    if enable_admin is not None:
        resolved = replace(resolved, enable_admin=enable_admin)
    state = MockState(resolved)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await state.close()

    app = FastAPI(
        title="OpenCode API Mock",
        version=resolved.version,
        lifespan=lifespan,
    )
    app.state.mock = state
    app.state.settings = resolved

    @app.exception_handler(ApiError)
    async def api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.body)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        field: str | None = None
        errors = exc.errors()
        if errors:
            location = errors[0].get("loc", ())
            field = ".".join(str(part) for part in location) or None
        return JSONResponse(
            status_code=400,
            content=invalid_request_error("Invalid request", field=field),
        )

    app.include_router(router)
    if resolved.enable_admin:
        app.include_router(admin_router)

    return app


app = create_app()
