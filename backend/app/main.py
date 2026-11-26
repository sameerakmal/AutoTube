from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from httpx import BaseTransport
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api import settings, system, youtube
from app.core.config import AppConfig
from app.core.youtube_logging import install_youtube_log_redaction
from app.database.session import create_database_engine
from app.tools.youtube import YouTubeProblem


def create_app(config: AppConfig | None = None, *, youtube_transport: BaseTransport | None = None) -> FastAPI:
    install_youtube_log_redaction()
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        application.state.config = config if config is not None else AppConfig()
        engine = create_database_engine(application.state.config.database_url)
        application.state.engine = engine
        application.state.youtube_transport = youtube_transport
        try:
            yield
        finally:
            engine.dispose()

    application = FastAPI(title="AutoTube AI", version="0.1.0", lifespan=lifespan)

    @application.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Validation errors should identify invalid fields without echoing their values.
        details = [
            {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
            for error in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": details})

    @application.exception_handler(YouTubeProblem)
    async def youtube_error(_: Request, exc: YouTubeProblem) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code, content={"detail": {"code": exc.code, "message": str(exc)}},
            headers=youtube.NO_STORE,
        )

    application.include_router(system.router, prefix="/api/v1")
    application.include_router(settings.router, prefix="/api/v1")
    application.include_router(youtube.router, prefix="/api/v1")
    application.include_router(youtube.videos, prefix="/api/v1")
    return application


app = create_app()
