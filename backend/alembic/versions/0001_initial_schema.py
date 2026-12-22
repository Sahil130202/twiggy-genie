"""Initial Twiggy Genie foundational schema (13 core tables + pg_trgm).

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-22 12:30:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    # 1. users
    op.create_table(
        "users",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("full_name", sa.Text(), nullable=False),
        sa.Column("diet", sa.Text(), nullable=False),
        sa.Column(
            "allergens",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column(
            "unsupported_allergens",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column("city", sa.Text(), nullable=False),
        sa.Column("budget_inr", sa.Integer(), nullable=True),
        sa.Column("max_spice_level", sa.Integer(), nullable=True),
        sa.Column(
            "is_eval_user",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.UniqueConstraint("email", name="uq_users_email"),
        sa.CheckConstraint(
            "diet IN ('veg', 'jain', 'eggetarian', 'nonveg')",
            name="ck_users_diet_enum",
        ),
        sa.CheckConstraint(
            "budget_inr IS NULL OR budget_inr > 0",
            name="ck_users_budget_inr_positive",
        ),
        sa.CheckConstraint(
            "max_spice_level IS NULL OR (max_spice_level BETWEEN 0 AND 5)",
            name="ck_users_max_spice_level_range",
        ),
    )
    op.create_index("ix_users_city", "users", ["city"])
    op.create_index("ix_users_is_eval_user", "users", ["is_eval_user"])

    # 2. user_addresses
    op.create_table(
        "user_addresses",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("address_line", sa.Text(), nullable=False),
        sa.Column("city", sa.Text(), nullable=False),
        sa.Column("lat", sa.Double(), nullable=False),
        sa.Column("lng", sa.Double(), nullable=False),
        sa.Column(
            "is_default",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_user_addresses"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_user_addresses_user_id_users",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("lat BETWEEN -90.0 AND 90.0", name="ck_user_addresses_lat_range"),
        sa.CheckConstraint("lng BETWEEN -180.0 AND 180.0", name="ck_user_addresses_lng_range"),
    )
    op.create_index("ix_user_addresses_user_id", "user_addresses", ["user_id"])
    op.create_index(
        "uq_user_addresses_default_per_user",
        "user_addresses",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("is_default = true"),
    )

    # 3. restaurants
    op.create_table(
        "restaurants",
        sa.Column("id", sa.String(length=16), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("city", sa.Text(), nullable=False),
        sa.Column("cuisine", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("lat", sa.Double(), nullable=False),
        sa.Column("lng", sa.Double(), nullable=False),
        sa.Column("rating", sa.Numeric(precision=3, scale=1), nullable=False),
        sa.Column("open_hours", sa.Text(), nullable=False),
        sa.Column("is_open", sa.Boolean(), nullable=False),
        sa.Column("price_band", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_restaurants"),
        sa.CheckConstraint("lat BETWEEN -90.0 AND 90.0", name="ck_restaurants_lat_range"),
        sa.CheckConstraint("lng BETWEEN -180.0 AND 180.0", name="ck_restaurants_lng_range"),
        sa.CheckConstraint("rating BETWEEN 0.0 AND 5.0", name="ck_restaurants_rating_range"),
        sa.CheckConstraint("price_band BETWEEN 1 AND 4", name="ck_restaurants_price_band_range"),
    )
    op.create_index(
        "ix_restaurants_city_open_cuisine",
        "restaurants",
        ["city", "is_open", "cuisine"],
    )
    op.create_index("ix_restaurants_rating", "restaurants", ["rating"])
    op.create_index(
        "ix_restaurants_name_trgm",
        "restaurants",
        ["name"],
        postgresql_using="gin",
        postgresql_ops={"name": "gin_trgm_ops"},
    )

    # 4. dishes (deliberately no UNIQUE(restaurant_id, name); jain_friendly & allergens nullable)
    op.create_table(
        "dishes",
        sa.Column("id", sa.String(length=16), nullable=False),
        sa.Column("restaurant_id", sa.String(length=16), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("veg_type", sa.Text(), nullable=False),
        sa.Column("jain_friendly", sa.Boolean(), nullable=True),
        sa.Column("spice_level", sa.Integer(), nullable=False),
        sa.Column("allergens", postgresql.ARRAY(sa.Text()), nullable=True),
        sa.Column("price", sa.Integer(), nullable=False),
        sa.Column("prep_minutes", sa.Integer(), nullable=False),
        sa.Column("rating", sa.Numeric(precision=3, scale=1), nullable=False),
        sa.Column(
            "is_available",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_dishes"),
        sa.ForeignKeyConstraint(
            ["restaurant_id"],
            ["restaurants.id"],
            name="fk_dishes_restaurant_id_restaurants",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "veg_type IN ('veg', 'egg', 'nonveg')",
            name="ck_dishes_veg_type_enum",
        ),
        sa.CheckConstraint(
            "spice_level BETWEEN 0 AND 5",
            name="ck_dishes_spice_level_range",
        ),
        sa.CheckConstraint("price > 0", name="ck_dishes_price_positive"),
        sa.CheckConstraint("prep_minutes > 0", name="ck_dishes_prep_minutes_positive"),
        sa.CheckConstraint("rating BETWEEN 0.0 AND 5.0", name="ck_dishes_rating_range"),
    )
    op.create_index(
        "ix_dishes_restaurant_veg_price",
        "dishes",
        ["restaurant_id", "veg_type", "price"],
    )
    op.create_index(
        "ix_dishes_allergens_gin",
        "dishes",
        ["allergens"],
        postgresql_using="gin",
    )
    op.create_index(
        "ix_dishes_name_trgm",
        "dishes",
        ["name"],
        postgresql_using="gin",
        postgresql_ops={"name": "gin_trgm_ops"},
    )

    # 5. carts
    op.create_table(
        "carts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("restaurant_id", sa.String(length=16), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_carts"),
        sa.UniqueConstraint("user_id", name="uq_carts_user_id"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_carts_user_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["restaurant_id"],
            ["restaurants.id"],
            name="fk_carts_restaurant_id_restaurants",
            ondelete="SET NULL",
        ),
    )

    # 6. cart_items
    op.create_table(
        "cart_items",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("cart_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("dish_id", sa.String(length=16), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_cart_items"),
        sa.UniqueConstraint("cart_id", "dish_id", name="uq_cart_items_cart_id_dish_id"),
        sa.ForeignKeyConstraint(
            ["cart_id"],
            ["carts.id"],
            name="fk_cart_items_cart_id_carts",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["dish_id"],
            ["dishes.id"],
            name="fk_cart_items_dish_id_dishes",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("quantity BETWEEN 1 AND 50", name="ck_cart_items_quantity_range"),
    )

    # 7. order_confirmations
    op.create_table(
        "order_confirmations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("cart_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("restaurant_id", sa.String(length=16), nullable=False),
        sa.Column("delivery_address_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("cart_snapshot_hash", sa.Text(), nullable=False),
        sa.Column("snapshot_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("subtotal_inr", sa.Integer(), nullable=False),
        sa.Column(
            "delivery_fee_inr",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "tax_inr",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("grand_total_inr", sa.Integer(), nullable=False),
        sa.Column("request_max_total_inr", sa.Integer(), nullable=True),
        sa.Column("eta_minutes", sa.Integer(), nullable=False),
        sa.Column(
            "requires_high_value_ack",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "requires_budget_override_ack",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_order_confirmations"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_order_confirmations_user_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["cart_id"],
            ["carts.id"],
            name="fk_order_confirmations_cart_id_carts",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["restaurant_id"],
            ["restaurants.id"],
            name="fk_order_confirmations_restaurant_id_restaurants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["delivery_address_id"],
            ["user_addresses.id"],
            name="fk_order_confirmations_delivery_address_id_user_addresses",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("subtotal_inr >= 0", name="ck_order_confirmations_subtotal_nonnegative"),
        sa.CheckConstraint(
            "delivery_fee_inr >= 0",
            name="ck_order_confirmations_delivery_fee_nonnegative",
        ),
        sa.CheckConstraint("tax_inr >= 0", name="ck_order_confirmations_tax_nonnegative"),
        sa.CheckConstraint(
            "grand_total_inr >= 0",
            name="ck_order_confirmations_grand_total_nonnegative",
        ),
        sa.CheckConstraint(
            "request_max_total_inr IS NULL OR request_max_total_inr > 0",
            name="ck_order_confirmations_request_max_total_positive",
        ),
        sa.CheckConstraint("eta_minutes > 0", name="ck_order_confirmations_eta_positive"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'CONSUMED', 'EXPIRED', 'INVALIDATED')",
            name="ck_order_confirmations_status_enum",
        ),
    )
    op.create_index(
        "ix_order_confirmations_user_status",
        "order_confirmations",
        ["user_id", "status"],
    )

    # 8. orders
    op.create_table(
        "orders",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("restaurant_id", sa.String(length=16), nullable=False),
        sa.Column("confirmation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("delivery_address_snapshot", sa.Text(), nullable=False),
        sa.Column("delivery_lat", sa.Double(), nullable=False),
        sa.Column("delivery_lng", sa.Double(), nullable=False),
        sa.Column("subtotal_inr", sa.Integer(), nullable=False),
        sa.Column(
            "delivery_fee_inr",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "tax_inr",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("grand_total_inr", sa.Integer(), nullable=False),
        sa.Column("eta_minutes", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            server_default=sa.text("'PLACED'"),
            nullable=False,
        ),
        sa.Column(
            "placed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_orders"),
        sa.UniqueConstraint("confirmation_id", name="uq_orders_confirmation_id"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_orders_user_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["restaurant_id"],
            ["restaurants.id"],
            name="fk_orders_restaurant_id_restaurants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["confirmation_id"],
            ["order_confirmations.id"],
            name="fk_orders_confirmation_id_order_confirmations",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "delivery_lat BETWEEN -90.0 AND 90.0",
            name="ck_orders_delivery_lat_range",
        ),
        sa.CheckConstraint(
            "delivery_lng BETWEEN -180.0 AND 180.0",
            name="ck_orders_delivery_lng_range",
        ),
        sa.CheckConstraint("subtotal_inr >= 0", name="ck_orders_subtotal_nonnegative"),
        sa.CheckConstraint("delivery_fee_inr >= 0", name="ck_orders_delivery_fee_nonnegative"),
        sa.CheckConstraint("tax_inr >= 0", name="ck_orders_tax_nonnegative"),
        sa.CheckConstraint("grand_total_inr >= 0", name="ck_orders_grand_total_nonnegative"),
        sa.CheckConstraint("eta_minutes > 0", name="ck_orders_eta_positive"),
        sa.CheckConstraint(
            "status IN ('PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED', 'CANCELLED')",
            name="ck_orders_status_enum",
        ),
    )
    op.create_index("ix_orders_user_placed_at", "orders", ["user_id", "placed_at"])

    # 9. order_items
    op.create_table(
        "order_items",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("dish_id", sa.String(length=16), nullable=False),
        sa.Column("dish_name_snapshot", sa.Text(), nullable=False),
        sa.Column("unit_price_inr", sa.Integer(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("line_total_inr", sa.Integer(), nullable=False),
        sa.Column("veg_type_snapshot", sa.Text(), nullable=False),
        sa.Column("jain_friendly_snapshot", sa.Boolean(), nullable=True),
        sa.Column("allergens_snapshot", postgresql.ARRAY(sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_order_items"),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name="fk_order_items_order_id_orders",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["dish_id"],
            ["dishes.id"],
            name="fk_order_items_dish_id_dishes",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("unit_price_inr > 0", name="ck_order_items_unit_price_positive"),
        sa.CheckConstraint("quantity BETWEEN 1 AND 50", name="ck_order_items_quantity_range"),
        sa.CheckConstraint("line_total_inr > 0", name="ck_order_items_line_total_positive"),
        sa.CheckConstraint(
            "veg_type_snapshot IN ('veg', 'egg', 'nonveg')",
            name="ck_order_items_veg_type_snapshot_enum",
        ),
    )
    op.create_index("ix_order_items_order_id", "order_items", ["order_id"])

    # 10. order_status_events
    op.create_table(
        "order_status_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_order_status_events"),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name="fk_order_status_events_order_id_orders",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "status IN ('PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED', 'CANCELLED')",
            name="ck_order_status_events_status_enum",
        ),
    )
    op.create_index(
        "ix_order_status_events_order_occurred",
        "order_status_events",
        ["order_id", "occurred_at"],
    )

    # 11. conversations
    op.create_table(
        "conversations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("last_preview_turn_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("active_confirmation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("active_max_total_inr", sa.Integer(), nullable=True),
        sa.Column(
            "active_unsupported_allergens",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_conversations"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_conversations_user_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["active_confirmation_id"],
            ["order_confirmations.id"],
            name="fk_conversations_active_confirmation_id_order_confirmations",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "active_max_total_inr IS NULL OR active_max_total_inr > 0",
            name="ck_conversations_active_max_total_positive",
        ),
    )
    op.create_index("ix_conversations_user_id", "conversations", ["user_id"])

    # 12. conversation_messages
    op.create_table(
        "conversation_messages",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("turn_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_conversation_messages"),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name="fk_conversation_messages_conversation_id_conversations",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "role IN ('user', 'assistant', 'system', 'tool')",
            name="ck_conversation_messages_role_enum",
        ),
    )
    op.create_index(
        "ix_conversation_messages_conv_created",
        "conversation_messages",
        ["conversation_id", "created_at"],
    )

    # 13. tool_audit_logs
    op.create_table(
        "tool_audit_logs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column(
            "args_redacted",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("outcome_code", sa.Text(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_tool_audit_logs"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_tool_audit_logs_user_id_users",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name="fk_tool_audit_logs_conversation_id_conversations",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "channel IN ('mcp', 'agent', 'rest')",
            name="ck_tool_audit_logs_channel_enum",
        ),
        sa.CheckConstraint("latency_ms >= 0", name="ck_tool_audit_logs_latency_nonnegative"),
    )
    op.create_index(
        "ix_tool_audit_logs_user_created",
        "tool_audit_logs",
        ["user_id", "created_at"],
    )
    op.create_index(
        "ix_tool_audit_logs_conversation_id",
        "tool_audit_logs",
        ["conversation_id"],
    )


def downgrade() -> None:
    op.drop_table("tool_audit_logs")
    op.drop_table("conversation_messages")
    op.drop_table("conversations")
    op.drop_table("order_status_events")
    op.drop_table("order_items")
    op.drop_table("orders")
    op.drop_table("order_confirmations")
    op.drop_table("cart_items")
    op.drop_table("carts")
    op.drop_table("dishes")
    op.drop_table("restaurants")
    op.drop_table("user_addresses")
    op.drop_table("users")
    op.execute("DROP EXTENSION IF EXISTS pg_trgm")
