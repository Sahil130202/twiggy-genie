"""Order preview, confirmation, placement, tracking, and cancellation schemas."""

from datetime import datetime
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.catalog import DishVegTypeLiteral

ConfirmationStatusLiteral = Literal["PENDING", "CONSUMED", "EXPIRED", "INVALIDATED"]
OrderStatusLiteral = Literal[
    "PLACED",
    "ACCEPTED",
    "PREPARING",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
    "CANCELLED",
]


class OrderPreviewRequest(BaseModel):
    """Payload for POST /api/orders/preview.

    Rejects client-supplied `user_id`, `confirmation_id`, `price`, `total`,
    `restaurant_id`, or safety flags via `extra="forbid"`.
    """

    model_config = ConfigDict(extra="forbid")

    delivery_address_id: uuid.UUID | None = None
    max_total_inr: int | None = Field(default=None, gt=0, le=10_000_000)
    conversation_id: uuid.UUID | None = None


class PreviewAddressSummary(BaseModel):
    """Saved delivery address bound to a preview confirmation."""

    id: uuid.UUID
    label: str
    address_line: str
    city: str
    lat: float
    lng: float


class PreviewItemResponse(BaseModel):
    """Server-priced item summary included in an order preview."""

    dish_id: str
    dish_name: str
    quantity: int
    unit_price_inr: int
    line_total_inr: int
    veg_type: DishVegTypeLiteral
    jain_friendly: bool | None
    allergens: list[str] | None
    prep_minutes: int


class OrderPreviewResponse(BaseModel):
    """Response for POST /api/orders/preview (omits internal snapshot hash)."""

    confirmation_id: uuid.UUID
    status: ConfirmationStatusLiteral
    created_at: datetime
    expires_at: datetime
    restaurant_id: str
    restaurant_name: str
    delivery_address: PreviewAddressSummary
    items: list[PreviewItemResponse]
    subtotal_inr: int
    delivery_fee_inr: int
    tax_inr: int
    grand_total_inr: int
    eta_minutes: int
    request_max_total_inr: int | None
    profile_budget_inr: int | None
    requires_budget_override_ack: bool
    high_value_threshold_inr: int
    requires_high_value_ack: bool


class OrderPlaceRequest(BaseModel):
    """Payload for POST /api/orders.

    Accepts strictly the server-issued `confirmation_id` and explicit boolean
    acknowledgments; rejects user IDs, prices, cart items, totals, or addresses.
    """

    model_config = ConfigDict(extra="forbid")

    confirmation_id: uuid.UUID
    high_value_ack: bool = False
    budget_override_ack: bool = False
    conversation_id: uuid.UUID | None = None


class OrderCancelRequest(BaseModel):
    """Optional payload for POST /api/orders/{order_id}/cancel."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, min_length=1, max_length=250)

    @field_validator("reason", mode="after")
    @classmethod
    def _clean_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be blank.")
        return cleaned


class OrderItemSnapshotResponse(BaseModel):
    """Immutable order item snapshot captured at order placement time."""

    id: uuid.UUID
    dish_id: str
    dish_name: str
    quantity: int
    unit_price_inr: int
    line_total_inr: int
    veg_type: DishVegTypeLiteral
    jain_friendly: bool | None
    allergens: list[str] | None


class OrderStatusEventResponse(BaseModel):
    """Ordered lifecycle state transition event."""

    id: uuid.UUID
    status: OrderStatusLiteral
    note: str | None
    occurred_at: datetime


class OrderResponse(BaseModel):
    """Complete historical order representation with immutable snapshots and events."""

    id: uuid.UUID
    confirmation_id: uuid.UUID
    restaurant_id: str
    restaurant_name: str
    status: OrderStatusLiteral
    delivery_address_snapshot: str
    delivery_lat: float
    delivery_lng: float
    subtotal_inr: int
    delivery_fee_inr: int
    tax_inr: int
    grand_total_inr: int
    eta_minutes: int
    placed_at: datetime
    cancelled_at: datetime | None
    updated_at: datetime
    items: list[OrderItemSnapshotResponse]
    status_events: list[OrderStatusEventResponse]


class OrderListResponse(BaseModel):
    """Paginated response envelope for GET /api/orders (backward-compatible)."""

    orders: list[OrderResponse]
    total: int
    limit: int = 20
    offset: int = 0
    has_more: bool = False
