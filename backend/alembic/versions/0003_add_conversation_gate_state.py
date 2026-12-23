"""Add persisted confirmation_gate_state JSONB column to conversations.

Revision ID: 0003_add_conversation_gate_state
Revises: 0002_fix_order_cascade_fks
Create Date: 2026-12-23 11:30:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0003_add_conversation_gate_state"
down_revision: str | Sequence[str] | None = "0002_fix_order_cascade_fks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column(
            "confirmation_gate_state",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("conversations", "confirmation_gate_state")
