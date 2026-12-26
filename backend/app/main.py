"""FastAPI application factory for Twiggy Genie (Phase 1 foundation)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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
from app.core.errors import AppError, register_exception_handlers
from app.core.logging import (
    configure_logging,
    reset_request_id,
    sanitize_request_id,
    set_request_id,
)
from app.core.rate_limit import (
    AsyncRateLimiter,
    RedisSlidingWindowRateLimiter,
    SlidingWindowRateLimiter,
    build_redis_client,
    check_redis_health,
)
from app.core.security import require_eval_token_header_secret, require_jwt_secret
from app.mcp_server.middleware import MCPSecurityASGIApp
from app.mcp_server.server import create_mcp_server

logger = logging.getLogger(__name__)


class RequestIdASGIApp:
    """Streaming-safe pure ASGI middleware binding X-Request-Id to logs & responses (F-24)."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        incoming: str | None = None
        for raw_name, raw_val in scope.get("headers", ()):
            if raw_name.lower() == b"x-request-id":
                try:
                    incoming = raw_val.decode("latin-1")
                except UnicodeDecodeError:
                    incoming = None
                break

        request_id = sanitize_request_id(incoming)
        token = set_request_id(request_id)

        async def _send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers = [h for h in headers if h[0].lower() != b"x-request-id"]
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self._app(scope, receive, _send_with_request_id)
        finally:
            reset_request_id(token)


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

        rate_limit_backend = settings.effective_rate_limit_backend
        redis_client = None
        if rate_limit_backend == "redis":
            if not settings.redis_url.strip():
                raise AppError(
                    code="SERVER_MISCONFIGURED",
                    message="REDIS_URL must be configured when RATE_LIMIT_BACKEND=redis.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            redis_client = build_redis_client(
                settings.redis_url,
                socket_timeout_seconds=settings.redis_socket_timeout_seconds,
                connect_timeout_seconds=settings.redis_connect_timeout_seconds,
            )

        def _make_limiter(
            namespace: str, max_requests: int, window_seconds: int
        ) -> AsyncRateLimiter:
            if redis_client is not None:
                return RedisSlidingWindowRateLimiter(
                    redis_client=redis_client,
                    namespace=namespace,
                    max_requests=max_requests,
                    window_seconds=window_seconds,
                    failure_mode=settings.rate_limit_redis_failure_mode,
                    fallback_max_keys=settings.rate_limit_local_max_keys,
                )
            return SlidingWindowRateLimiter(
                max_requests=max_requests,
                window_seconds=window_seconds,
                max_keys=settings.rate_limit_local_max_keys,
            )

        engine = build_async_engine(settings)
        app.state.settings = settings
        app.state.engine = engine
        app.state.session_factory = build_session_factory(engine)
        app.state.redis_client = redis_client
        app.state.eval_rate_limiter = _make_limiter(
            "eval",
            settings.eval_token_rate_limit_requests,
            settings.eval_token_rate_limit_window_seconds,
        )
        app.state.mcp_rate_limiter = _make_limiter(
            "mcp",
            settings.mcp_rate_limit_requests,
            settings.mcp_rate_limit_window_seconds,
        )
        app.state.auth_login_ip_rate_limiter = _make_limiter(
            "login_ip",
            settings.auth_login_ip_rate_limit_requests,
            settings.auth_login_rate_limit_window_seconds,
        )
        app.state.auth_login_account_rate_limiter = _make_limiter(
            "login_acct",
            settings.auth_login_account_rate_limit_requests,
            settings.auth_login_rate_limit_window_seconds,
        )
        app.state.auth_register_ip_rate_limiter = _make_limiter(
            "register_ip",
            settings.auth_register_ip_rate_limit_requests,
            settings.auth_register_rate_limit_window_seconds,
        )
        app.state.chat_user_rate_limiter = _make_limiter(
            "chat_user",
            settings.chat_user_rate_limit_requests,
            settings.chat_user_rate_limit_window_seconds,
        )
        app.state.order_preview_user_rate_limiter = _make_limiter(
            "preview_user",
            settings.order_preview_user_rate_limit_requests,
            settings.order_preview_user_rate_limit_window_seconds,
        )
        app.state.conversation_locks = ConversationTurnLockManager()
        app.state._cached_llm_provider = None
        logger.info(
            "Twiggy Genie backend starting",
            extra={
                "environment": settings.environment,
                "rate_limit_backend": rate_limit_backend,
                "rate_limit_redis_failure_mode": settings.rate_limit_redis_failure_mode,
            },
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
            if redis_client is not None:
                try:
                    await redis_client.aclose()
                except Exception:
                    logger.exception("Error while closing Redis rate-limit client")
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

    app.add_middleware(RequestIdASGIApp)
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
            "X-Request-Id",
        ],
        expose_headers=["X-Conversation-Id", "Retry-After", "X-Request-Id"],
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

    @app.get("/livez", tags=["system"])
    async def liveness_check(request: Request) -> JSONResponse:
        """Pure process liveness probe — intentionally independent of PostgreSQL and Redis (F-24)."""
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "alive",
                "service": "twiggy-genie-backend",
                "environment": request.app.state.settings.environment,
            },
        )

    @app.get("/readyz", tags=["system"])
    async def readiness_check(request: Request) -> JSONResponse:
        """Readiness probe verifying PostgreSQL and (when enabled) Redis availability (F-09, F-24)."""
        app_settings: Settings = request.app.state.settings
        db_ok, db_latency_ms = await check_database_health(
            request.app.state.engine,
            timeout_seconds=app_settings.db_health_timeout_seconds,
        )

        redis_client = getattr(request.app.state, "redis_client", None)
        redis_required = redis_client is not None
        redis_ok = True
        redis_latency_ms: float | None = None
        if redis_required:
            redis_ok, redis_latency_ms = await check_redis_health(
                redis_client,
                timeout_seconds=app_settings.redis_socket_timeout_seconds,
            )

        db_info = (
            {"status": "connected", "latency_ms": db_latency_ms}
            if db_ok
            else {"status": "disconnected", "error": "Database readiness check failed."}
        )
        redis_info = (
            {"status": "disabled"}
            if not redis_required
            else (
                {"status": "connected", "latency_ms": redis_latency_ms}
                if redis_ok
                else {"status": "disconnected", "error": "Redis readiness check failed."}
            )
        )

        all_ready = db_ok and redis_ok
        if not all_ready:
            logger.warning(
                "Readiness check failed",
                extra={"db_ready": db_ok, "redis_ready": redis_ok},
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK
            if all_ready
            else status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "ready" if all_ready else "not_ready",
                "service": "twiggy-genie-backend",
                "environment": app_settings.environment,
                "database": db_info,
                "redis": redis_info,
            },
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
