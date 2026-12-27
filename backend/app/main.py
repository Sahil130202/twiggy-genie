"""FastAPI application factory for Twiggy Genie (Phase 1 foundation)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
import hmac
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
    RateLimiterMetrics,
    RedisSlidingWindowRateLimiter,
    SlidingWindowRateLimiter,
    build_redis_client,
    check_redis_health,
    check_redis_write_readiness,
    collect_redis_telemetry,
    is_vercel_edge_trusted,
)
from app.core.security import (
    _validate_strong_production_secret,
    require_eval_token_header_secret,
    require_jwt_secret,
)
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
        if settings.is_hardened:
            require_jwt_secret(settings)
            if settings.jwt_algorithm != "HS256":
                raise AppError(
                    code="SERVER_MISCONFIGURED",
                    message="Unsupported JWT_ALGORITHM configured in staging/production.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            if settings.llm_provider.strip().lower() == "mock":
                raise AppError(
                    code="SERVER_MISCONFIGURED",
                    message="LLM_PROVIDER=mock is forbidden in staging/production.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            if settings.eval_token_endpoint_enabled:
                require_eval_token_header_secret(settings)
            if settings.effective_rate_limit_backend != "redis":
                raise AppError(
                    code="SERVER_MISCONFIGURED",
                    message="Staging/production requires RATE_LIMIT_BACKEND=redis (no local fallback).",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            if settings.rate_limit_redis_failure_mode != "fail_closed":
                raise AppError(
                    code="SERVER_MISCONFIGURED",
                    message="Staging/production requires RATE_LIMIT_REDIS_FAILURE_MODE=fail_closed.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            trusted_proxies = settings.trusted_proxy_ips_set
            if not trusted_proxies and not is_vercel_edge_trusted(
                settings.trusted_proxy_platform
            ):
                raise AppError(
                    code="SERVER_MISCONFIGURED",
                    message="TRUSTED_PROXY_IPS must be explicitly configured in staging/production.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            if any(entry in {"0.0.0.0/0", "::/0", "*"} for entry in trusted_proxies):
                raise AppError(
                    code="SERVER_MISCONFIGURED",
                    message="TRUSTED_PROXY_IPS must not contain wildcard ranges in staging/production.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            if settings.metrics_bearer_token.strip():
                _validate_strong_production_secret(settings.metrics_bearer_token)

        rate_limit_backend = settings.effective_rate_limit_backend
        rate_limiter_metrics = RateLimiterMetrics()
        redis_client = None
        if rate_limit_backend == "redis":
            sentinel_nodes = settings.redis_sentinel_node_list
            if not settings.redis_url.strip() and not sentinel_nodes:
                raise AppError(
                    code="SERVER_MISCONFIGURED",
                    message="REDIS_URL or REDIS_SENTINEL_NODES must be configured when RATE_LIMIT_BACKEND=redis.",
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            redis_client = build_redis_client(
                settings.redis_url,
                socket_timeout_seconds=settings.redis_socket_timeout_seconds,
                connect_timeout_seconds=settings.redis_connect_timeout_seconds,
                tls_ca_cert=settings.redis_tls_ca_cert,
                tls_certfile=settings.redis_tls_certfile,
                tls_keyfile=settings.redis_tls_keyfile,
                tls_cert_reqs=settings.redis_tls_cert_reqs,
                sentinel_nodes=sentinel_nodes or None,
                sentinel_master_name=settings.redis_sentinel_master_name,
                sentinel_password=settings.redis_sentinel_password,
                redis_password=settings.redis_password,
                redis_db=settings.redis_db,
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
                    metrics=rate_limiter_metrics,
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
        app.state.rate_limiter_metrics = rate_limiter_metrics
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
        docs_url=None if settings.is_hardened else "/docs",
        redoc_url=None if settings.is_hardened else "/redoc",
        openapi_url=None if settings.is_hardened else "/openapi.json",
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
        redis_failure_reason: str | None = None
        redis_telemetry: dict[str, object] | None = None
        if redis_required:
            redis_ok, redis_latency_ms, redis_failure_reason = (
                await check_redis_write_readiness(
                    redis_client,
                    timeout_seconds=app_settings.redis_socket_timeout_seconds,
                )
            )
            rl_metrics_ready: RateLimiterMetrics | None = getattr(
                request.app.state, "rate_limiter_metrics", None
            )
            if rl_metrics_ready is not None:
                rl_metrics_ready.record_write_readiness(redis_ok, redis_failure_reason)
            if redis_ok:
                redis_telemetry = await collect_redis_telemetry(
                    redis_client,
                    timeout_seconds=app_settings.redis_socket_timeout_seconds,
                    warn_ratio=app_settings.redis_memory_pressure_warn_ratio,
                )

        db_info = (
            {"status": "connected", "latency_ms": db_latency_ms}
            if db_ok
            else {"status": "disconnected", "error": "Database readiness check failed."}
        )
        redis_info: dict[str, object] = (
            {"status": "disabled"}
            if not redis_required
            else (
                {
                    "status": "connected",
                    "write_ready": True,
                    "latency_ms": redis_latency_ms,
                    **(redis_telemetry or {}),
                }
                if redis_ok
                else {
                    "status": (
                        "disconnected"
                        if redis_failure_reason in (None, "connection_error")
                        else "unhealthy"
                    ),
                    "write_ready": False,
                    "reason": redis_failure_reason or "connection_error",
                    "error": "Redis write-readiness check failed.",
                }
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

    @app.get("/metrics", tags=["system"], include_in_schema=False)
    async def prometheus_metrics(request: Request) -> PlainTextResponse:
        """Prometheus exposition metrics for Redis memory pressure, evictions & rate-limiter errors (O-2, A-08).

        In production (`ENVIRONMENT=production`), requires `METRICS_BEARER_TOKEN`;
        when the token is unset in production, `/metrics` fails closed (404 disabled).
        """
        app_settings: Settings = request.app.state.settings
        required_token = app_settings.metrics_bearer_token.strip()
        if app_settings.is_hardened and not required_token:
            return PlainTextResponse(
                content="Metrics endpoint disabled.\n",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        if required_token:
            auth_header = request.headers.get("authorization", "")
            expected = f"Bearer {required_token}"
            if not hmac.compare_digest(auth_header.encode("utf-8"), expected.encode("utf-8")):
                return PlainTextResponse(
                    content="Unauthorized\n",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                )

        rl_metrics: RateLimiterMetrics | None = getattr(
            request.app.state, "rate_limiter_metrics", None
        )
        snap = rl_metrics.snapshot() if rl_metrics is not None else {}
        lines = [
            "# HELP twiggy_rate_limiter_requests_allowed_total Total requests allowed by Redis rate limiter.",
            "# TYPE twiggy_rate_limiter_requests_allowed_total counter",
            f"twiggy_rate_limiter_requests_allowed_total {snap.get('requests_allowed_total', 0)}",
            "# HELP twiggy_rate_limiter_requests_rejected_429_total Total HTTP 429 rejections.",
            "# TYPE twiggy_rate_limiter_requests_rejected_429_total counter",
            f"twiggy_rate_limiter_requests_rejected_429_total {snap.get('requests_rejected_429_total', 0)}",
            "# HELP twiggy_rate_limiter_redis_errors_total Total Redis errors encountered by rate limiter.",
            "# TYPE twiggy_rate_limiter_redis_errors_total counter",
            f"twiggy_rate_limiter_redis_errors_total {snap.get('redis_errors_total', 0)}",
            "# HELP twiggy_rate_limiter_fail_closed_503_total Total fail-closed HTTP 503 responses due to Redis errors.",
            "# TYPE twiggy_rate_limiter_fail_closed_503_total counter",
            f"twiggy_rate_limiter_fail_closed_503_total {snap.get('fail_closed_503_total', 0)}",
            "# HELP twiggy_rate_limiter_degraded_fallback_total Total requests handled by degraded local fallback.",
            "# TYPE twiggy_rate_limiter_degraded_fallback_total counter",
            f"twiggy_rate_limiter_degraded_fallback_total {snap.get('degraded_fallback_total', 0)}",
        ]

        redis_client = getattr(request.app.state, "redis_client", None)
        if redis_client is not None:
            # Strictly read-only Redis telemetry: NEVER perform Redis writes on /metrics scrapes.
            telemetry = await collect_redis_telemetry(
                redis_client,
                timeout_seconds=app_settings.redis_socket_timeout_seconds,
                warn_ratio=app_settings.redis_memory_pressure_warn_ratio,
            )
            last_write_err = snap.get("last_redis_write_error_reason")

            if telemetry is None:
                redis_up = 0
                redis_readonly = 1 if last_write_err == "readonly" else 0
                redis_oom = 1 if last_write_err == "oom" else 0
            else:
                tel_readonly = bool(telemetry.get("is_readonly_replica", False))
                tel_oom = bool(telemetry.get("is_oom_saturated", False))
                tel_ratio = float(telemetry.get("memory_utilization_ratio", 0.0) or 0.0)
                tel_maxmem = int(telemetry.get("maxmemory_bytes", 0) or 0)
                tel_role = telemetry.get("role")

                passive_oom = bool(
                    last_write_err == "oom" and tel_maxmem > 0 and tel_ratio >= 0.90
                )
                passive_readonly = bool(
                    last_write_err == "readonly" and tel_role != "master"
                )

                redis_readonly = 1 if (tel_readonly or passive_readonly) else 0
                redis_oom = 1 if (tel_oom or passive_oom) else 0
                redis_up = 0 if (redis_readonly or redis_oom) else 1

            lines.extend(
                [
                    "# HELP twiggy_redis_up 1 when Redis is reachable and write-capable (read-only telemetry, no scrape writes), 0 otherwise.",
                    "# TYPE twiggy_redis_up gauge",
                    f"twiggy_redis_up {redis_up}",
                    "# HELP twiggy_redis_readonly 1 when Redis is observed in a READONLY replica state, 0 otherwise.",
                    "# TYPE twiggy_redis_readonly gauge",
                    f"twiggy_redis_readonly {redis_readonly}",
                    "# HELP twiggy_redis_oom_saturated 1 when Redis noeviction memory is saturated/OOM, 0 otherwise.",
                    "# TYPE twiggy_redis_oom_saturated gauge",
                    f"twiggy_redis_oom_saturated {redis_oom}",
                ]
            )
            if telemetry is not None:
                lines.extend(
                    [
                        "# HELP twiggy_redis_used_memory_bytes Current Redis used_memory in bytes.",
                        "# TYPE twiggy_redis_used_memory_bytes gauge",
                        f"twiggy_redis_used_memory_bytes {telemetry['used_memory_bytes']}",
                        "# HELP twiggy_redis_maxmemory_bytes Configured Redis maxmemory in bytes.",
                        "# TYPE twiggy_redis_maxmemory_bytes gauge",
                        f"twiggy_redis_maxmemory_bytes {telemetry['maxmemory_bytes']}",
                        "# HELP twiggy_redis_memory_utilization_ratio Redis used_memory / maxmemory ratio.",
                        "# TYPE twiggy_redis_memory_utilization_ratio gauge",
                        f"twiggy_redis_memory_utilization_ratio {telemetry['memory_utilization_ratio']}",
                        "# HELP twiggy_redis_evicted_keys_total Total keys evicted by Redis maxmemory policy.",
                        "# TYPE twiggy_redis_evicted_keys_total counter",
                        f"twiggy_redis_evicted_keys_total {telemetry['evicted_keys']}",
                    ]
                )

        return PlainTextResponse(
            content="\n".join(lines) + "\n",
            media_type="text/plain; version=0.0.4; charset=utf-8",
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
