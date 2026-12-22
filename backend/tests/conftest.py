"""Shared pytest fixtures backed by a real PostgreSQL test database."""

from collections.abc import AsyncIterator
import os
from pathlib import Path
import subprocess
import sys

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import Settings

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
DATASET_DIR = REPO_ROOT / "data" / "twiggy_genie_v1"


def get_test_database_url() -> str:
    """Resolve real PostgreSQL URL for tests (never SQLite)."""
    url = os.environ.get("TEST_DATABASE_URL") or Settings().test_database_url
    assert url.startswith("postgresql+asyncpg://"), (
        f"Tests must run against PostgreSQL, got: {url}"
    )
    return url


def run_alembic(args: list[str], database_url: str) -> subprocess.CompletedProcess[str]:
    """Execute the Alembic CLI against the specified PostgreSQL URL."""
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"Alembic {' '.join(args)} failed (exit {result.returncode}):\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return result


@pytest.fixture(scope="session")
def test_db_url() -> str:
    return get_test_database_url()


@pytest.fixture(scope="session", autouse=True)
def migrated_test_db(test_db_url: str) -> str:
    """Ensure the test database starts from a clean Alembic migration at head."""
    run_alembic(["downgrade", "base"], test_db_url)
    run_alembic(["upgrade", "head"], test_db_url)
    return test_db_url


@pytest_asyncio.fixture
async def db_engine(migrated_test_db: str) -> AsyncIterator[AsyncEngine]:
    """Provide an async PostgreSQL engine bound to the current event loop."""
    engine = create_async_engine(migrated_test_db, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Provide a clean async session with all tables truncated before each test."""
    async with db_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE "
                "tool_audit_logs, conversation_messages, conversations, "
                "order_status_events, order_items, orders, order_confirmations, "
                "cart_items, carts, dishes, restaurants, user_addresses, users "
                "RESTART IDENTITY CASCADE"
            )
        )
    factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    async with factory() as session:
        yield session
