"""Order confirmation, order, order item, and order status event ORM models."""

from datetime import datetime
from typing import Any
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


class OrderConfirmation(Base):
    """Two-phase checkout preview snapshot authorizing a single order placement."""

    __tablename__ = "order_confirmations"
    __table_args__ = (
        CheckConstraint("subtotal_inr >= 0", name="subtotal_nonnegative"),
        CheckConstraint("delivery_fee_inr >= 0", name="delivery_fee_nonnegative"),
        CheckConstraint("tax_inr >= 0", name="tax_nonnegative"),
        CheckConstraint("grand_total_inr >= 0", name="grand_total_nonnegative"),
        CheckConstraint(
            "grand_total_inr = subtotal_inr + delivery_fee_inr + tax_inr",
            name="grand_total_arithmetic",
        ),
        CheckConstraint(
            "request_max_total_inr IS NULL OR request_max_total_inr > 0",
            name="request_max_total_positive",
        ),
        CheckConstraint("eta_minutes > 0", name="eta_positive"),
        CheckConstraint(
            "status IN ('PENDING', 'CONSUMED', 'EXPIRED', 'INVALIDATED')",
            name="status_enum",
        ),
        Index("ix_order_confirmations_user_status", "user_id", "status"),
        Index("ix_order_confirmations_status_expires", "status", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    cart_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("carts.id", ondelete="SET NULL"),
        nullable=True,
    )
    restaurant_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("restaurants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    delivery_address_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("user_addresses.id", ondelete="SET NULL"),
        nullable=True,
    )
    cart_snapshot_hash: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    subtotal_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    delivery_fee_inr: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    tax_inr: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    grand_total_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    request_max_total_inr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    eta_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    requires_high_value_ack: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    requires_budget_override_ack: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="PENDING",
        server_default=text("'PENDING'"),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class Order(Base):
    """Placed food delivery order uniquely linked to one consumed confirmation."""

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("delivery_lat BETWEEN -90.0 AND 90.0", name="delivery_lat_range"),
        CheckConstraint("delivery_lng BETWEEN -180.0 AND 180.0", name="delivery_lng_range"),
        CheckConstraint("subtotal_inr >= 0", name="subtotal_nonnegative"),
        CheckConstraint("delivery_fee_inr >= 0", name="delivery_fee_nonnegative"),
        CheckConstraint("tax_inr >= 0", name="tax_nonnegative"),
        CheckConstraint("grand_total_inr >= 0", name="grand_total_nonnegative"),
        CheckConstraint(
            "grand_total_inr = subtotal_inr + delivery_fee_inr + tax_inr",
            name="grand_total_arithmetic",
        ),
        CheckConstraint("eta_minutes > 0", name="eta_positive"),
        CheckConstraint(
            "status IN ('PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED', 'CANCELLED')",
            name="status_enum",
        ),
        CheckConstraint(
            "(status = 'CANCELLED') = (cancelled_at IS NOT NULL)",
            name="cancelled_at_consistency",
        ),
        Index("ix_orders_user_placed_at", "user_id", "placed_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    restaurant_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("restaurants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    confirmation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("order_confirmations.id", ondelete="NO ACTION"),
        nullable=False,
        unique=True,
    )
    delivery_address_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    delivery_lat: Mapped[float] = mapped_column(Double, nullable=False)
    delivery_lng: Mapped[float] = mapped_column(Double, nullable=False)
    subtotal_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    delivery_fee_inr: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    tax_inr: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    grand_total_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    eta_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="PLACED",
        server_default=text("'PLACED'"),
    )
    placed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    status_events: Mapped[list["OrderStatusEvent"]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class OrderItem(Base):
    """Immutable dish snapshot captured at order placement time."""

    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("unit_price_inr > 0", name="unit_price_positive"),
        CheckConstraint("quantity BETWEEN 1 AND 50", name="quantity_range"),
        CheckConstraint("line_total_inr > 0", name="line_total_positive"),
        CheckConstraint(
            "line_total_inr = unit_price_inr * quantity",
            name="line_total_arithmetic",
        ),
        CheckConstraint(
            "veg_type_snapshot IN ('veg', 'egg', 'nonveg')",
            name="veg_type_snapshot_enum",
        ),
        Index("ix_order_items_order_id", "order_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    dish_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("dishes.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dish_name_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    unit_price_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    line_total_inr: Mapped[int] = mapped_column(Integer, nullable=False)
    veg_type_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    jain_friendly_snapshot: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    allergens_snapshot: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)

    order: Mapped[Order] = relationship(back_populates="items")


class OrderStatusEvent(Base):
    """Append-only lifecycle state transition log for an order."""

    __tablename__ = "order_status_events"
    __table_args__ = (
        UniqueConstraint(
            "order_id",
            "status",
            name="uq_order_status_events_order_id_status",
        ),
        CheckConstraint(
            "status IN ('PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED', 'CANCELLED')",
            name="status_enum",
        ),
        Index("ix_order_status_events_order_occurred", "order_id", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    order: Mapped[Order] = relationship(back_populates="status_events")
