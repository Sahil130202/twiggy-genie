"""FastAPI application factory for Twiggy Genie (Phase 1 foundation)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.routing import Route

from app.agent.orchestrator import ConversationTurnLockManager
from app.api.auth import router as auth_router
from app.api.cart import router as cart_router
from app.api.chat import router as chat_router
from app.api.conversations import router as conversations_router
from app.api.eval_auth import router as eval_auth_router
from app.api.orders import router as orders_router
from app.api.profile import router as profile_router
from app.api.restaurants import router as restaurants_router
from app.core.config import Settings, get_settings
from app.core.db import build_async_engine, build_session_factory, check_database_health
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import require_eval_token_header_secret, require_jwt_secret
from app.mcp_server.middleware import MCPSecurityASGIApp
from app.mcp_server.server import create_mcp_server

logger = logging.getLogger(__name__)


def create_app(settings_override: Settings | None = None) -> FastAPI:
    """Build and configure the FastAPI application instance."""
    settings = settings_override or get_settings()
    configure_logging(settings.log_level)

    mcp_server = create_mcp_server()
    mcp_session_manager = StreamableHTTPSessionManager(
        app=mcp_server,
        stateless=True,
        json_response=False,
        max_request_body_size=settings.mcp_max_body_bytes,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if settings.is_production:
            require_jwt_secret(settings)
            if settings.jwt_algorithm != "HS256":
                raise RuntimeError("Unsupported JWT_ALGORITHM configured in production.")
            if settings.eval_token_endpoint_enabled:
                require_eval_token_header_secret(settings)
        engine = build_async_engine(settings)
        app.state.settings = settings
        app.state.engine = engine
        app.state.session_factory = build_session_factory(engine)
        app.state.eval_rate_limiter = SlidingWindowRateLimiter(
            max_requests=settings.eval_token_rate_limit_requests,
            window_seconds=settings.eval_token_rate_limit_window_seconds,
        )
        app.state.mcp_rate_limiter = SlidingWindowRateLimiter(
            max_requests=settings.mcp_rate_limit_requests,
            window_seconds=settings.mcp_rate_limit_window_seconds,
        )
        app.state.auth_login_ip_rate_limiter = SlidingWindowRateLimiter(
            max_requests=settings.auth_login_ip_rate_limit_requests,
            window_seconds=settings.auth_login_rate_limit_window_seconds,
        )
        app.state.auth_login_account_rate_limiter = SlidingWindowRateLimiter(
            max_requests=settings.auth_login_account_rate_limit_requests,
            window_seconds=settings.auth_login_rate_limit_window_seconds,
        )
        app.state.auth_register_ip_rate_limiter = SlidingWindowRateLimiter(
            max_requests=settings.auth_register_ip_rate_limit_requests,
            window_seconds=settings.auth_register_rate_limit_window_seconds,
        )
        app.state.chat_user_rate_limiter = SlidingWindowRateLimiter(
            max_requests=settings.chat_user_rate_limit_requests,
            window_seconds=settings.chat_user_rate_limit_window_seconds,
        )
        app.state.order_preview_user_rate_limiter = SlidingWindowRateLimiter(
            max_requests=settings.order_preview_user_rate_limit_requests,
            window_seconds=settings.order_preview_user_rate_limit_window_seconds,
        )
        app.state.conversation_locks = ConversationTurnLockManager()
        app.state._cached_llm_provider = None
        logger.info(
            "Twiggy Genie backend starting",
            extra={"environment": settings.environment},
        )
        try:
            async with mcp_session_manager.run():
                yield
        finally:
            cached_provider = getattr(app.state, "_cached_llm_provider", None)
            if cached_provider is not None and hasattr(cached_provider, "aclose"):
                try:
                    await cached_provider.aclose()
                except Exception:
                    logger.exception("Error while closing cached LLM provider")
            app.state._cached_llm_provider = None
            await engine.dispose()
            logger.info("Twiggy Genie backend shutdown complete")

    app = FastAPI(
        title="Twiggy Genie API",
        version="0.5.0-a",
        description="Twiggy Genie backend (Phase 5A / M4A: Commerce API + Authenticated Streamable HTTP MCP Server + Safe Genie Agent Backend).",
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None if settings.is_production else "/redoc",
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Accept",
            "X-Eval-Token-Secret",
        ],
        expose_headers=["X-Conversation-Id", "Retry-After"],
    )
    register_exception_handlers(app)

    app.include_router(auth_router)
    app.include_router(eval_auth_router)
    app.include_router(profile_router)
    app.include_router(restaurants_router)
    app.include_router(cart_router)
    app.include_router(orders_router)
    app.include_router(conversations_router)
    app.include_router(chat_router)

    # Mount single official MCP Streamable HTTP endpoint at /mcp (no trailing-slash 307).
    mcp_asgi_app = MCPSecurityASGIApp(
        fastapi_app=app,
        session_manager=mcp_session_manager,
    )
    app.router.routes.append(
        Route(
            "/mcp",
            endpoint=mcp_asgi_app,
            methods=["GET", "POST", "DELETE"],
            name="mcp_streamable_http",
            include_in_schema=False,
        )
    )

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
