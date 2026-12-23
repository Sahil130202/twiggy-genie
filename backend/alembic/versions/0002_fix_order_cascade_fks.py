"""Fix order_confirmations and orders foreign-key cascade behavior for safe user/address cleanup.

Revision ID: 0002_fix_order_cascade_fks
Revises: 0001_initial_schema
Create Date: 2026-12-23 10:15:00
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_fix_order_cascade_fks"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "order_confirmations",
        "cart_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.alter_column(
        "order_confirmations",
        "delivery_address_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )

    op.drop_constraint(
        "fk_order_confirmations_cart_id_carts",
        "order_confirmations",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_order_confirmations_cart_id_carts",
        "order_confirmations",
        "carts",
        ["cart_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.drop_constraint(
        "fk_order_confirmations_delivery_address_id_user_addresses",
        "order_confirmations",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_order_confirmations_delivery_address_id_user_addresses",
        "order_confirmations",
        "user_addresses",
        ["delivery_address_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.drop_constraint(
        "fk_orders_confirmation_id_order_confirmations",
        "orders",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_orders_confirmation_id_order_confirmations",
        "orders",
        "order_confirmations",
        ["confirmation_id"],
        ["id"],
        ondelete="NO ACTION",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_orders_confirmation_id_order_confirmations",
        "orders",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_orders_confirmation_id_order_confirmations",
        "orders",
        "order_confirmations",
        ["confirmation_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.drop_constraint(
        "fk_order_confirmations_delivery_address_id_user_addresses",
        "order_confirmations",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_order_confirmations_delivery_address_id_user_addresses",
        "order_confirmations",
        "user_addresses",
        ["delivery_address_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.drop_constraint(
        "fk_order_confirmations_cart_id_carts",
        "order_confirmations",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_order_confirmations_cart_id_carts",
        "order_confirmations",
        "carts",
        ["cart_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.alter_column(
        "order_confirmations",
        "delivery_address_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
    op.alter_column(
        "order_confirmations",
        "cart_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
