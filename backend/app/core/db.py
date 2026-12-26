"""Async SQLAlchemy 2.0 engine, session factory, and health check utilities."""

import asyncio
from collections.abc import AsyncIterator
import time

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings


def build_async_engine(settings: Settings) -> AsyncEngine:
    """Create a configured SQLAlchemy 2.0 async engine with PostgreSQL session timeouts (F-24)."""
    return create_async_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=1800,
        connect_args={
            "timeout": settings.db_connect_timeout_seconds,
            "command_timeout": settings.db_command_timeout_seconds,
            "server_settings": {
                "statement_timeout": str(settings.db_statement_timeout_ms),
                "lock_timeout": str(settings.db_lock_timeout_ms),
                "idle_in_transaction_session_timeout": str(
                    settings.db_idle_in_transaction_timeout_ms
                ),
            },
        },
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
