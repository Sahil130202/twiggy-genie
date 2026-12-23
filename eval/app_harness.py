"""Run the real Twiggy Genie FastAPI application in-process against PostgreSQL."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, AsyncIterator

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"

for _p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

DEFAULT_DB_URL = "postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_eval"
EVAL_JWT_FALLBACK = "m6-evaluation-harness-only-jwt-secret-key-not-for-production-0001"


def resolve_database_url(explicit: str | None = None) -> str:
    return explicit or os.environ.get("EVAL_DATABASE_URL") or os.environ.get("TEST_DATABASE_URL") or DEFAULT_DB_URL


def build_settings(database_url: str, **overrides: Any):
    from app.core.config import Settings

    base: dict[str, Any] = dict(
        database_url=database_url,
        jwt_secret=os.environ.get("JWT_SECRET") or EVAL_JWT_FALLBACK,
        environment="test",
        log_level="WARNING",
        enable_eval_token_endpoint=True,
        eval_token_ttl_minutes=120,
        # Harness batches hammer a single loopback IP; raise anti-abuse ceilings (config only).
        eval_token_rate_limit_requests=10_000,
        mcp_rate_limit_requests=100_000,
        llm_timeout_seconds=float(os.environ.get("LLM_TIMEOUT_SECONDS", "60")),
    )
    base.update(overrides)
    return Settings(**base)


def alembic_upgrade_head(database_url: str) -> None:
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    res = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(BACKEND_DIR), env=env,
                         capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"alembic upgrade head failed: {res.stderr[-800:]}")


async def seed_if_needed(database_url: str) -> dict[str, int]:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.seed.load_dataset import seed_dataset

    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as s:
            await seed_dataset(s, DATASET_DIR)
        async with factory() as s:
            r = (await s.execute(text("SELECT count(*) FROM restaurants"))).scalar_one()
            d = (await s.execute(text("SELECT count(*) FROM dishes"))).scalar_one()
        return {"restaurants": int(r), "dishes": int(d)}
    finally:
        await engine.dispose()


@asynccontextmanager
async def running_app(settings: Any, provider: Any | None = None) -> AsyncIterator[Any]:
    """Start the real app lifespan inside a single dedicated task (matches Uvicorn)."""
    from app.main import create_app

    app = create_app(settings)
    if provider is not None:
        app.state.llm_provider = provider
    started, stop = asyncio.Event(), asyncio.Event()
    errors: list[BaseException] = []

    async def _run() -> None:
        try:
            async with app.router.lifespan_context(app):
                started.set()
                await stop.wait()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
            started.set()

    task = asyncio.create_task(_run())
    await started.wait()
    if errors:
        raise errors[0]
    try:
        yield app
    finally:
        stop.set()
        await task


def asgi_client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eval.local", timeout=300.0)
