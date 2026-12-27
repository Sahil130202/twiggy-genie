"""Wave 3B DB constraints, concurrent-safe cart triggers, and performance indexes (F-03, F-16, F-20).

Revision ID: 0005_wave3_db_constraints_and_indexes
Revises: 0004_add_revoked_tokens
Create Date: 2026-12-27 11:15:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = "0005_wave3_db_constraints_and_indexes"
down_revision: str | None = "0004_add_revoked_tokens"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _run_readonly_integrity_preflight() -> None:
    """Verify existing database rows satisfy every new invariant BEFORE applying constraints.

    Never silently alters inconsistent financial or domain records—aborts upgrade
    with exact violation counts so an operator can inspect anomalies explicitly.
    """
    conn = op.get_bind()
    checks: list[tuple[str, str]] = [
        (
            "order_status_events duplicate (order_id, status)",
            """
            SELECT COUNT(*) FROM (
                SELECT order_id, status
                FROM order_status_events
                GROUP BY order_id, status
                HAVING COUNT(*) > 1
            ) dup
            """,
        ),
        (
            "order_confirmations arithmetic mismatch",
            """
            SELECT COUNT(*) FROM order_confirmations
            WHERE grand_total_inr <> (subtotal_inr + delivery_fee_inr + tax_inr)
            """,
        ),
        (
            "orders arithmetic mismatch",
            """
            SELECT COUNT(*) FROM orders
            WHERE grand_total_inr <> (subtotal_inr + delivery_fee_inr + tax_inr)
            """,
        ),
        (
            "orders cancelled_at consistency mismatch",
            """
            SELECT COUNT(*) FROM orders
            WHERE (status = 'CANCELLED') <> (cancelled_at IS NOT NULL)
            """,
        ),
        (
            "order_items line_total arithmetic mismatch",
            """
            SELECT COUNT(*) FROM order_items
            WHERE line_total_inr <> (unit_price_inr * quantity)
            """,
        ),
        (
            "carts version < 1",
            """
            SELECT COUNT(*) FROM carts
            WHERE version < 1
            """,
        ),
        (
            "cart_items restaurant mismatch or NULL cart.restaurant_id",
            """
            SELECT COUNT(*) FROM cart_items ci
            JOIN carts c ON c.id = ci.cart_id
            JOIN dishes d ON d.id = ci.dish_id
            WHERE c.restaurant_id IS NULL OR c.restaurant_id <> d.restaurant_id
            """,
        ),
    ]

    failures: list[str] = []
    for label, query in checks:
        bad_count = int(conn.execute(sa.text(query)).scalar_one())
        if bad_count > 0:
            failures.append(f"{label}: {bad_count} violating row(s)")

    if failures:
        raise RuntimeError(
            "Wave 3B preflight integrity check failed; refusing to silently modify data: "
            + "; ".join(failures)
        )


def upgrade() -> None:
    # Ensure alembic_version.version_num accommodates descriptive >32-char revision IDs.
    op.execute(
        sa.text("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(64);")
    )

    # 0. Strict read-only data-integrity preflight (never silently mutates records).
    _run_readonly_integrity_preflight()

    # 1. F-03: Database-enforced uniqueness on order lifecycle events (order_id, status).
    op.create_unique_constraint(
        "uq_order_status_events_order_id_status",
        "order_status_events",
        ["order_id", "status"],
    )

    # 2. F-16: Financial arithmetic, cancellation consistency, and Cart.version >= 1 checks.
    op.create_check_constraint(
        op.f("ck_order_confirmations_grand_total_arithmetic"),
        "order_confirmations",
        "grand_total_inr = subtotal_inr + delivery_fee_inr + tax_inr",
    )
    op.create_check_constraint(
        op.f("ck_orders_grand_total_arithmetic"),
        "orders",
        "grand_total_inr = subtotal_inr + delivery_fee_inr + tax_inr",
    )
    op.create_check_constraint(
        op.f("ck_orders_cancelled_at_consistency"),
        "orders",
        "(status = 'CANCELLED') = (cancelled_at IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_order_items_line_total_arithmetic"),
        "order_items",
        "line_total_inr = unit_price_inr * quantity",
    )
    op.create_check_constraint(
        op.f("ck_carts_version_positive"),
        "carts",
        "version >= 1",
    )

    # 3. F-16: Concurrency-safe PostgreSQL triggers enforcing single-restaurant cart consistency.
    #    - `cart_items` trigger acquires `FOR SHARE` on the parent `carts` row so concurrent
    #      `INSERT INTO cart_items` and `UPDATE carts SET restaurant_id = ...` serialize safely
    #      without race windows and without conflicting with `users -> carts -> cart_items` locks.
    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION enforce_cart_item_restaurant_consistency()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            DECLARE
                v_cart_restaurant_id VARCHAR(16);
                v_dish_restaurant_id VARCHAR(16);
            BEGIN
                SELECT restaurant_id INTO v_cart_restaurant_id
                FROM carts
                WHERE id = NEW.cart_id
                FOR SHARE;

                SELECT restaurant_id INTO v_dish_restaurant_id
                FROM dishes
                WHERE id = NEW.dish_id;

                IF v_cart_restaurant_id IS NULL
                   OR v_dish_restaurant_id IS NULL
                   OR v_cart_restaurant_id <> v_dish_restaurant_id THEN
                    RAISE EXCEPTION
                        'Cart item dish % (restaurant %) does not match cart % restaurant %',
                        NEW.dish_id, v_dish_restaurant_id, NEW.cart_id, v_cart_restaurant_id
                        USING ERRCODE = '23514',
                              CONSTRAINT = 'ck_cart_items_restaurant_consistency';
                END IF;

                RETURN NEW;
            END;
            $$;
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TRIGGER trg_cart_items_restaurant_consistency
            BEFORE INSERT OR UPDATE OF cart_id, dish_id
            ON cart_items
            FOR EACH ROW
            EXECUTE FUNCTION enforce_cart_item_restaurant_consistency();
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION enforce_cart_restaurant_change_consistency()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                IF OLD.restaurant_id IS DISTINCT FROM NEW.restaurant_id THEN
                    IF EXISTS (
                        SELECT 1
                        FROM cart_items ci
                        JOIN dishes d ON d.id = ci.dish_id
                        WHERE ci.cart_id = NEW.id
                          AND (NEW.restaurant_id IS NULL OR d.restaurant_id <> NEW.restaurant_id)
                    ) THEN
                        RAISE EXCEPTION
                            'Cannot change cart % restaurant_id to % while mismatched items exist',
                            NEW.id, NEW.restaurant_id
                            USING ERRCODE = '23514',
                                  CONSTRAINT = 'ck_carts_restaurant_consistency';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            $$;
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TRIGGER trg_carts_restaurant_change_consistency
            BEFORE UPDATE OF restaurant_id
            ON carts
            FOR EACH ROW
            EXECUTE FUNCTION enforce_cart_restaurant_change_consistency();
            """
        )
    )

    # 4. F-20: Targeted PostgreSQL indexes for catalog search, conversations & maintenance.
    op.create_index(
        "ix_restaurants_city_open_lower_cuisine",
        "restaurants",
        ["city", "is_open", sa.text("lower(cuisine)")],
        unique=False,
    )
    op.create_index(
        "ix_restaurants_description_trgm",
        "restaurants",
        ["description"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"description": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_restaurants_cuisine_trgm",
        "restaurants",
        ["cuisine"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"cuisine": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_conversations_user_updated",
        "conversations",
        ["user_id", sa.text("updated_at DESC"), sa.text("id DESC")],
        unique=False,
    )
    op.create_index(
        "ix_order_confirmations_status_expires",
        "order_confirmations",
        ["status", "expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_users_eval_created_at",
        "users",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("is_eval_user = true"),
    )


def downgrade() -> None:
    op.drop_index("ix_users_eval_created_at", table_name="users")
    op.drop_index("ix_order_confirmations_status_expires", table_name="order_confirmations")
    op.drop_index("ix_conversations_user_updated", table_name="conversations")
    op.drop_index("ix_restaurants_cuisine_trgm", table_name="restaurants")
    op.drop_index("ix_restaurants_description_trgm", table_name="restaurants")
    op.drop_index("ix_restaurants_city_open_lower_cuisine", table_name="restaurants")

    op.execute(sa.text("DROP TRIGGER IF EXISTS trg_carts_restaurant_change_consistency ON carts;"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS enforce_cart_restaurant_change_consistency();"))
    op.execute(sa.text("DROP TRIGGER IF EXISTS trg_cart_items_restaurant_consistency ON cart_items;"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS enforce_cart_item_restaurant_consistency();"))

    op.drop_constraint(op.f("ck_carts_version_positive"), "carts", type_="check")
    op.drop_constraint(
        op.f("ck_order_items_line_total_arithmetic"), "order_items", type_="check"
    )
    op.drop_constraint(
        op.f("ck_orders_cancelled_at_consistency"), "orders", type_="check"
    )
    op.drop_constraint(
        op.f("ck_orders_grand_total_arithmetic"), "orders", type_="check"
    )
    op.drop_constraint(
        op.f("ck_order_confirmations_grand_total_arithmetic"),
        "order_confirmations",
        type_="check",
    )
    op.drop_constraint(
        op.f("uq_order_status_events_order_id_status"),
        "order_status_events",
        type_="unique",
    )
