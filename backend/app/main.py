from asyncio import to_thread
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import Thread

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from httpx import BaseTransport

from app.agents.provider import ResearchProblem
from app.api import dashboard, dashboard_auth, settings, system, youtube
from app.core.config import BACKEND_DIR, AppConfig
from app.core.youtube_logging import install_youtube_log_redaction
from app.database.session import create_database_engine
from app.services.automation import Scheduler
from app.services.dashboard_jobs import BackgroundJobs
from app.tools.video_tools import VideoProblem
from app.tools.youtube import YouTubeProblem


def create_app(config: AppConfig | None = None, *, youtube_transport: BaseTransport | None = None) -> FastAPI:
    install_youtube_log_redaction()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        application.state.config = config if config is not None else AppConfig()
        engine = create_database_engine(application.state.config.database_url)
        application.state.engine = engine
        application.state.youtube_transport = youtube_transport
        application.state.dashboard_sessions = dashboard_auth.DashboardSessions()
        application.state.dashboard_jobs = BackgroundJobs()
        scheduler = Scheduler(engine, application.state.config, youtube_transport)
        application.state.scheduler = scheduler
        worker = Thread(target=scheduler.serve, name="autotube-scheduler", daemon=True)
        worker.start()
        try:
            yield
        finally:
            scheduler.stop.set()
            scheduler.wake.set()
            await to_thread(worker.join)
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

    @application.middleware("http")
    async def private_api(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(("/api/v1/dashboard", "/api/v1/videos", "/api/v1/youtube/status")):
            response.headers.update(dashboard_auth.NO_STORE)
        return response

    @application.exception_handler(ResearchProblem)
    @application.exception_handler(VideoProblem)
    async def workflow_error(_: Request, exc: ResearchProblem | VideoProblem) -> JSONResponse:
        status = 409 if exc.code == "active_run" else 422
        if exc.code in {"live_setup", "missing_settings"}:
            status = 503
        elif exc.code in {"unknown_run", "unknown_video"}:
            status = 404
        return JSONResponse(status_code=status, content={"detail": {"code": exc.code, "message": str(exc)}},
                            headers=dashboard_auth.NO_STORE)

    application.include_router(dashboard_auth.router, prefix="/api/v1")
    application.include_router(dashboard.router, prefix="/api/v1")
    application.include_router(system.router, prefix="/api/v1")
    application.include_router(settings.router, prefix="/api/v1")
    application.include_router(youtube.router, prefix="/api/v1")
    application.include_router(youtube.videos, prefix="/api/v1")
    dist = BACKEND_DIR.parent / "frontend" / "dist"
    if (dist / "index.html").is_file() and (dist / "assets").is_dir():
        application.mount("/dashboard/assets", StaticFiles(directory=dist / "assets"), name="dashboard assets")

        @application.get("/dashboard", include_in_schema=False)
        def dashboard_root():
            return RedirectResponse("/dashboard/")

        @application.get("/dashboard/{page:path}", include_in_schema=False)
        def dashboard_page(page: str):
            return FileResponse(dist / "index.html", headers={
                **dashboard_auth.NO_STORE,
                "Content-Security-Policy": (
                    "default-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; "
                    "style-src 'self' 'unsafe-inline'; media-src 'self'; object-src 'none'; "
                    "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                ),
                "X-Content-Type-Options": "nosniff",
            })

    return application


app = create_app()
