"""Async SQLAlchemy 2.0 engine, session factory, and health check utilities."""

import asyncio
from collections.abc import AsyncIterator
import os
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings


def normalize_asyncpg_url(raw_url: str) -> str:
    """Normalize managed Postgres URLs (e.g. Neon) for SQLAlchemy + asyncpg.

    - Converts `postgres://` or `postgresql://` to `postgresql+asyncpg://`.
    - Maps `sslmode=...` to asyncpg's `ssl=...` query param.
    - Drops `channel_binding` (unsupported by asyncpg).
    """
    url = raw_url.strip()
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    parts = urlsplit(url)
    if not parts.query:
        return url

    params: list[tuple[str, str]] = []
    has_ssl = any(k.lower() == "ssl" for k, _ in parse_qsl(parts.query, keep_blank_values=True))
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        lowered = key.lower()
        if lowered == "channel_binding":
            continue
        if lowered == "sslmode":
            if not has_ssl and value:
                params.append(("ssl", value))
            continue
        params.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def is_pgbouncer_pooler_url(url: str) -> bool:
    """Return True when the hostname targets a PgBouncer transaction pooler (e.g. Neon `-pooler`)."""
    host = (urlsplit(url).hostname or "").lower()
    return "-pooler." in host or host.endswith("-pooler")


def build_async_engine(settings: Settings) -> AsyncEngine:
    """Create a configured SQLAlchemy 2.0 async engine with PostgreSQL session timeouts (F-24).

    On PgBouncer transaction-pooled URLs (e.g. Neon `-pooler`), disables asyncpg's
    prepared-statement cache and skips unsupported startup `server_settings` so
    pooled handshakes succeed; apply role-level timeouts on Neon directly instead.
    """
    db_url = normalize_asyncpg_url(settings.database_url)
    uses_pooler = is_pgbouncer_pooler_url(db_url)
    is_serverless = os.environ.get("VERCEL") == "1"

    connect_args: dict[str, object] = {
        "timeout": settings.db_connect_timeout_seconds,
        "command_timeout": settings.db_command_timeout_seconds,
    }
    if uses_pooler:
        connect_args["statement_cache_size"] = 0
        connect_args["prepared_statement_name_func"] = (
            lambda: f"__asyncpg_{uuid.uuid4().hex}__"
        )
    else:
        connect_args["server_settings"] = {
            "statement_timeout": str(settings.db_statement_timeout_ms),
            "lock_timeout": str(settings.db_lock_timeout_ms),
            "idle_in_transaction_session_timeout": str(
                settings.db_idle_in_transaction_timeout_ms
            ),
        }

    pool_size = min(settings.db_pool_size, 2) if (uses_pooler or is_serverless) else settings.db_pool_size
    max_overflow = (
        min(settings.db_max_overflow, 3)
        if (uses_pooler or is_serverless)
        else settings.db_max_overflow
    )
    pool_recycle = 300 if (uses_pooler or is_serverless) else 1800

    return create_async_engine(
        db_url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=pool_recycle,
        connect_args=connect_args,
    )


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory bound to the given engine."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a request-scoped async DB session."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        yield session


async def check_database_health(
    engine: AsyncEngine, timeout_seconds: float = 2.0
) -> tuple[bool, float | None]:
    """Verify PostgreSQL connectivity with a bounded timeout."""
    start = time.perf_counter()

    async def _ping() -> None:
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT 1"))
            if result.scalar_one() != 1:
                raise RuntimeError("Unexpected database ping result")

    try:
        await asyncio.wait_for(_ping(), timeout=timeout_seconds)
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
        return True, elapsed_ms
    except Exception:
        return False, None
