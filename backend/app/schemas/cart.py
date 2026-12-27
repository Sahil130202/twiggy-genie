"""Persistent cart request and response schemas with strict extra='forbid' validation."""

from datetime import datetime
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.catalog import DishVegTypeLiteral
from app.services.safety_service import AllergenStatus

MAX_CART_ITEM_QUANTITY = 50


class CartItemAddRequest(BaseModel):
    """Payload for POST /api/cart/items.

    Rejects client-supplied `user_id`, `restaurant_id`, `price`, `unit_price`, or
    any unrecognized property via `extra="forbid"`.
    """

    model_config = ConfigDict(extra="forbid")

    dish_id: str = Field(min_length=1, max_length=64)
    quantity: int = Field(default=1, ge=1, le=MAX_CART_ITEM_QUANTITY)
    max_total_inr: int | None = Field(default=None, gt=0, le=10_000_000)
    replace_cart: bool = False
    conversation_id: uuid.UUID | None = None
    expected_version: int | None = Field(default=None, ge=1)

    @field_validator("dish_id", mode="after")
    @classmethod
    def _clean_dish_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("dish_id must not be blank.")
        return cleaned


class CartItemUpdateRequest(BaseModel):
    """Payload for PATCH /api/cart/items/{dish_id} (new absolute quantity 1..50)."""

    model_config = ConfigDict(extra="forbid")

    quantity: int = Field(ge=1, le=MAX_CART_ITEM_QUANTITY)
    max_total_inr: int | None = Field(default=None, gt=0, le=10_000_000)
    conversation_id: uuid.UUID | None = None
    expected_version: int | None = Field(default=None, ge=1)


class CartRemoveIncompatibleRequest(BaseModel):
    """Optional payload for POST /api/cart/remove-incompatible (F-10)."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: uuid.UUID | None = None
    expected_version: int | None = Field(default=None, ge=1)


class CartItemResponse(BaseModel):
    """Server-priced cart line item with live availability and SafetyGuardrailService status."""

    dish_id: str
    dish_name: str
    quantity: int
    unit_price_inr: int
    line_total_inr: int
    veg_type: DishVegTypeLiteral
    jain_friendly: bool | None
    allergens: list[str] | None
    is_available: bool
    restaurant_is_open: bool
    diet_compatible: bool
    allergen_status: AllergenStatus
    matched_allergens: list[str]
    unsupported_allergens: list[str]
    safe_for_user: bool
    reason_code: str | None


class CartResponse(BaseModel):
    """Structured persistent cart response using transparent ₹0 fee/tax demo pricing.

    Note: `exceeds_profile_budget` and `requires_high_value_ack` are informational
    indicators for the later preview/placement workflow; cart mutations never
    silently enforce `users.budget_inr` as a hard cap and never consume acknowledgments.
    """

    cart_id: uuid.UUID | None
    version: int
    restaurant_id: str | None
    restaurant_name: str | None
    restaurant_is_open: bool | None
    items: list[CartItemResponse]
    item_count: int
    total_quantity: int
    subtotal_inr: int
    delivery_fee_inr: int = 0
    tax_inr: int = 0
    grand_total_inr: int
    all_items_safe: bool
    all_items_available: bool
    profile_budget_inr: int | None
    exceeds_profile_budget: bool
    high_value_threshold_inr: int
    requires_high_value_ack: bool
    updated_at: datetime | None
