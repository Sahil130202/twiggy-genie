"""FastAPI application factory for Twiggy Genie (Phase 1 foundation)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.core.config import Settings, get_settings
from app.core.db import build_async_engine, build_session_factory, check_database_health
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging

logger = logging.getLogger(__name__)


def create_app(settings_override: Settings | None = None) -> FastAPI:
    """Build and configure the FastAPI application instance."""
    settings = settings_override or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = build_async_engine(settings)
        app.state.settings = settings
        app.state.engine = engine
        app.state.session_factory = build_session_factory(engine)
        logger.info(
            "Twiggy Genie backend starting",
            extra={"environment": settings.environment},
        )
        try:
            yield
        finally:
            await engine.dispose()
            logger.info("Twiggy Genie backend shutdown complete")

    app = FastAPI(
        title="Twiggy Genie API",
        version="0.1.0",
        description="Twiggy Genie foundational backend (Phase 1 infrastructure).",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    register_exception_handlers(app)

    @app.get("/health", tags=["system"])
    async def health_check(request: Request) -> JSONResponse:
        """Report service health and live PostgreSQL connectivity."""
        is_connected, latency_ms = await check_database_health(
            request.app.state.engine,
            timeout_seconds=request.app.state.settings.db_health_timeout_seconds,
        )
        if is_connected:
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "status": "healthy",
                    "service": "twiggy-genie-backend",
                    "environment": request.app.state.settings.environment,
                    "database": {
                        "status": "connected",
                        "latency_ms": latency_ms,
                    },
                },
            )

        logger.warning("Health check failed: database unreachable")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unhealthy",
                "service": "twiggy-genie-backend",
                "environment": request.app.state.settings.environment,
                "database": {
                    "status": "disconnected",
                    "error": "Database connectivity check failed.",
                },
            },
        )

    return app


app = create_app()
