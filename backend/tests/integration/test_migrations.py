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


async def _has_column(engine: AsyncEngine, table: str, column: str) -> bool:
    async with engine.connect() as conn:
        res = await conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        )
        return res.scalar_one_or_none() == 1


async def test_alembic_upgrade_downgrade_reupgrade_cycle(
    db_engine: AsyncEngine,
    test_db_url: str,
) -> None:
    """Verify downgrade steps clean additive migrations and re-upgrade restores full schema."""
    # Start at head (0004) -> verify all core tables, revoked_tokens, pg_trgm, and gate state exist.
    tables_at_head = await _public_tables(db_engine)
    assert EXPECTED_TABLES.issubset(tables_at_head)
    assert "revoked_tokens" in tables_at_head
    assert await _has_pg_trgm(db_engine)
    assert await _has_column(db_engine, "conversations", "confirmation_gate_state")

    # Downgrade one revision (0004 -> 0003) and verify revoked_tokens dropped cleanly.
    run_alembic(["downgrade", "-1"], test_db_url)
    tables_at_0003 = await _public_tables(db_engine)
    assert EXPECTED_TABLES.issubset(tables_at_0003)
    assert "revoked_tokens" not in tables_at_0003
    assert await _has_column(db_engine, "conversations", "confirmation_gate_state")

    # Downgrade one more revision (0003 -> 0002) and verify confirmation_gate_state dropped cleanly.
    run_alembic(["downgrade", "-1"], test_db_url)
    tables_at_prev = await _public_tables(db_engine)
    assert EXPECTED_TABLES.issubset(tables_at_prev)
    assert await _has_pg_trgm(db_engine)
    assert not await _has_column(db_engine, "conversations", "confirmation_gate_state")

    # Downgrade all the way to base (empty schema) in disposable test DB.
    run_alembic(["downgrade", "base"], test_db_url)
    tables_after_downgrade = await _public_tables(db_engine)
    assert EXPECTED_TABLES.isdisjoint(tables_after_downgrade)
    assert "revoked_tokens" not in tables_after_downgrade
    assert not await _has_pg_trgm(db_engine)

    # Upgrade back to head cleanly.
    run_alembic(["upgrade", "head"], test_db_url)
    tables_reupgraded = await _public_tables(db_engine)
    assert EXPECTED_TABLES.issubset(tables_reupgraded)
    assert "revoked_tokens" in tables_reupgraded
    assert await _has_pg_trgm(db_engine)
    assert await _has_column(db_engine, "conversations", "confirmation_gate_state")

    # Re-running upgrade head when already at head must be a clean no-op.
    run_alembic(["upgrade", "head"], test_db_url)
