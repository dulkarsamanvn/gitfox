from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.api.llm import create_llm_router
from app.api.pull_requests import create_pull_requests_router
from app.api.reviews import create_reviews_router
from app.core.config import Settings, get_settings
from app.db.database import Database
from app.services.llm_configuration import LLM_SETTINGS_PATH, LlmConfigurationStore
from app.services.review_runner import ReviewRunner
from app.services.review_store import ReviewStore, ReviewStoreError
from app.workflows.review import build_review_graph


def create_app(
    settings: Settings | None = None,
    *,
    llm_settings_path: Path | None = None,
    database: Database | None = None,
) -> FastAPI:
    settings = settings if settings is not None else get_settings()
    database = database if database is not None else Database(settings.database_url)
    llm_settings_path = llm_settings_path or settings.llm_settings_file or LLM_SETTINGS_PATH
    reviews = ReviewStore(database.engine)
    llm = LlmConfigurationStore(settings, llm_settings_path)
    runner = ReviewRunner(
        build_review_graph(settings, llm, reviews), reviews, settings.max_concurrent_reviews
    )

    @asynccontextmanager
    async def lifespan(_application: FastAPI) -> AsyncIterator[None]:
        try:
            # Reviews cannot survive a restart; do not leave them pending forever.
            await run_in_threadpool(reviews.fail_interrupted)
        except ReviewStoreError:
            pass  # Storage is optional at startup; /ready reports it.
        try:
            yield
        finally:
            await runner.shutdown()
            await run_in_threadpool(database.close)

    application = FastAPI(
        title=settings.app_name,
        description="AI-powered GitHub Pull Request Review Agent",
        version="1.0.0",
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[str(origin).rstrip("/") for origin in settings.cors_origins],
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )
    application.include_router(create_pull_requests_router(settings))
    application.include_router(create_llm_router(settings, llm_settings_path))
    application.include_router(create_reviews_router(settings, reviews, llm, runner))

    @application.get("/")
    def home() -> dict[str, str]:
        return {
            "message": f"Welcome to {settings.app_name}",
            "status": "running",
        }

    @application.get("/health", tags=["health"])
    def health() -> dict[str, str]:
        """Application liveness, independent of database availability."""
        return {"status": "ok"}

    @application.get(
        "/ready",
        tags=["health"],
        responses={503: {"description": "Database unavailable or not configured"}},
    )
    def ready() -> JSONResponse:
        """Database readiness, verified with an authenticated SELECT 1."""
        is_ready = database.is_ready()
        return JSONResponse(
            status_code=200 if is_ready else 503,
            content={
                "status": "ok" if is_ready else "not_ready",
                "database": "ok" if is_ready else "unavailable",
            },
        )

    return application


app = create_app()
