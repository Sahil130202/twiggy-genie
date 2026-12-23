"""Alembic migration lifecycle tests against a clean PostgreSQL database."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import run_alembic

EXPECTED_TABLES = {
    "users",
    "user_addresses",
    "restaurants",
    "dishes",
    "carts",
    "cart_items",
    "order_confirmations",
    "orders",
    "order_items",
    "order_status_events",
    "conversations",
    "conversation_messages",
    "tool_audit_logs",
}


async def _public_tables(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
            )
        )
        return {row[0] for row in rows.all()}


async def _has_pg_trgm(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        res = await conn.execute(
            text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
        )
        return res.scalar_one_or_none() == 1


async def test_alembic_upgrade_downgrade_reupgrade_cycle(
    db_engine: AsyncEngine,
    test_db_url: str,
) -> None:
    """Verify downgrade -1 cleans schema and re-running upgrade head restores all tables + pg_trgm."""
    # Start at head -> verify all 13 tables & pg_trgm exist.
    tables_at_head = await _public_tables(db_engine)
    assert EXPECTED_TABLES.issubset(tables_at_head)
    assert await _has_pg_trgm(db_engine)

    # Downgrade one revision (0002 -> 0001) and verify tables remain intact.
    run_alembic(["downgrade", "-1"], test_db_url)
    tables_at_0001 = await _public_tables(db_engine)
    assert EXPECTED_TABLES.issubset(tables_at_0001)
    assert await _has_pg_trgm(db_engine)

    # Downgrade all the way to base (empty schema) in disposable test DB.
    run_alembic(["downgrade", "base"], test_db_url)
    tables_after_downgrade = await _public_tables(db_engine)
    assert EXPECTED_TABLES.isdisjoint(tables_after_downgrade)
    assert not await _has_pg_trgm(db_engine)

    # Upgrade back to head cleanly.
    run_alembic(["upgrade", "head"], test_db_url)
    tables_reupgraded = await _public_tables(db_engine)
    assert EXPECTED_TABLES.issubset(tables_reupgraded)
    assert await _has_pg_trgm(db_engine)

    # Re-running upgrade head when already at head must be a clean no-op.
    run_alembic(["upgrade", "head"], test_db_url)
