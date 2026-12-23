"""Strict Pydantic v2 input schemas for all eight mandatory MCP tools.

Every model enforces:
- `extra="forbid"` (emits `additionalProperties: false` in MCP JSON Schema),
  rejecting caller-supplied `user_id`, `price`, `unit_price`, `bypass_safety`,
  or any undocumented override field.
- `allow_inf_nan=False` (rejects NaN and +/-Infinity numeric inputs).
- Strict integer/boolean typing (`StrictInt`, `StrictBool`) so booleans are not
  coerced to integers and strings like `"false"` are not coerced to `True`.
"""

import math
import uuid

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    field_validator,
    model_validator,
)

from app.core.constants import normalize_city
from app.schemas.auth import DietLiteral
from app.schemas.cart import MAX_CART_ITEM_QUANTITY

_STRICT_MCP_CONFIG = ConfigDict(extra="forbid", allow_inf_nan=False)


def _clean_optional_text(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank.")
    return cleaned


def _clean_required_text(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank.")
    return cleaned


class MCPSearchRestaurantsInput(BaseModel):
    """Tool 1 (`search_restaurants`): search restaurants using all 8 catalog filters."""

    model_config = _STRICT_MCP_CONFIG

    city: str | None = Field(
        default=None,
        description="City filter (defaults to authenticated user's profile city). Supported: Bengaluru, Chennai, Delhi, Hyderabad, Mumbai, Pune.",
    )
    cuisine: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Optional cuisine filter (case-insensitive).",
    )
    diet: DietLiteral | None = Field(
        default=None,
        description="Optional dietary compatibility filter (veg, jain, eggetarian, nonveg). May tighten but never loosens the user's profile diet.",
    )
    max_dish_price: StrictInt | None = Field(
        default=None,
        gt=0,
        le=1_000_000,
        description="Maximum price in INR of an individual eligible dish (distinct from cumulative order max_total_inr).",
    )
    min_rating: float | None = Field(
        default=None,
        ge=0.0,
        le=5.0,
        description="Minimum restaurant rating between 0.0 and 5.0.",
    )
    max_eta_minutes: StrictInt | None = Field(
        default=None,
        gt=0,
        le=600,
        description="Maximum estimated delivery time in minutes.",
    )
    min_spice: StrictInt | None = Field(
        default=None,
        ge=0,
        le=5,
        description="Minimum inclusive dish spice level (0 to 5).",
    )
    max_spice: StrictInt | None = Field(
        default=None,
        ge=0,
        le=5,
        description="Maximum inclusive dish spice level (0 to 5).",
    )
    only_open: StrictBool = Field(
        default=True,
        description="When true, exclude closed restaurants.",
    )
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Optional free-text search matching restaurant name, description, cuisine, or safe dish names.",
    )
    delivery_address_id: uuid.UUID | None = Field(
        default=None,
        description="Optional saved delivery address UUID owned by the authenticated user for ETA calculation.",
    )
    limit: StrictInt = Field(
        default=20,
        ge=1,
        le=120,
        description="Maximum number of restaurants to return (1 to 120).",
    )

    @field_validator("city", mode="after")
    @classmethod
    def _validate_city(cls, value: str | None) -> str | None:
        return None if value is None else normalize_city(value)

    @field_validator("cuisine", mode="after")
    @classmethod
    def _validate_cuisine(cls, value: str | None) -> str | None:
        return _clean_optional_text(value, "cuisine")

    @field_validator("query", mode="after")
    @classmethod
    def _validate_query(cls, value: str | None) -> str | None:
        return _clean_optional_text(value, "query")

    @field_validator("min_rating", mode="before")
    @classmethod
    def _reject_bool_rating(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("min_rating must be a finite number, not a boolean.")
        return value

    @field_validator("min_rating", mode="after")
    @classmethod
    def _validate_finite_rating(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("min_rating must be a finite number.")
        return value

    @model_validator(mode="after")
    def _validate_spice_range(self) -> "MCPSearchRestaurantsInput":
        if (
            self.min_spice is not None
            and self.max_spice is not None
            and self.min_spice > self.max_spice
        ):
            raise ValueError("min_spice must be less than or equal to max_spice.")
        return self


class MCPGetMenuInput(BaseModel):
    """Tool 2 (`get_menu`): retrieve a restaurant's menu with per-dish safety annotations."""

    model_config = _STRICT_MCP_CONFIG

    restaurant_id: str = Field(
        min_length=1,
        max_length=64,
        description="Exact restaurant ID (e.g., R001).",
    )
    delivery_address_id: uuid.UUID | None = Field(
        default=None,
        description="Optional owned delivery address UUID for dish ETA calculation.",
    )
    only_safe: StrictBool = Field(
        default=False,
        description="When true, return only dishes verified safe for the authenticated user.",
    )
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Optional dish name search filter.",
    )
    max_dish_price: StrictInt | None = Field(
        default=None,
        gt=0,
        le=1_000_000,
        description="Optional maximum individual dish price in INR.",
    )
    min_spice: StrictInt | None = Field(default=None, ge=0, le=5)
    max_spice: StrictInt | None = Field(default=None, ge=0, le=5)

    @field_validator("restaurant_id", mode="after")
    @classmethod
    def _validate_restaurant_id(cls, value: str) -> str:
        return _clean_required_text(value, "restaurant_id")

    @field_validator("query", mode="after")
    @classmethod
    def _validate_query(cls, value: str | None) -> str | None:
        return _clean_optional_text(value, "query")

    @model_validator(mode="after")
    def _validate_spice_range(self) -> "MCPGetMenuInput":
        if (
            self.min_spice is not None
            and self.max_spice is not None
            and self.min_spice > self.max_spice
        ):
            raise ValueError("min_spice must be less than or equal to max_spice.")
        return self


class MCPAddToCartInput(BaseModel):
    """Tool 3 (`add_to_cart`): add or increment a dish in the user's persistent cart."""

    model_config = _STRICT_MCP_CONFIG

    dish_id: str = Field(
        min_length=1,
        max_length=64,
        description="Exact dish ID to add (e.g., D0001).",
    )
    quantity: StrictInt = Field(
        default=1,
        ge=1,
        le=MAX_CART_ITEM_QUANTITY,
        description="Quantity to add (integer between 1 and 50).",
    )
    max_total_inr: StrictInt | None = Field(
        default=None,
        gt=0,
        le=10_000_000,
        description="Optional hard request-specific maximum cart total in INR.",
    )
    replace_cart: StrictBool = Field(
        default=False,
        description="When true, atomically replace existing cart items with this dish.",
    )

    @field_validator("dish_id", mode="after")
    @classmethod
    def _validate_dish_id(cls, value: str) -> str:
        return _clean_required_text(value, "dish_id")


class MCPViewCartInput(BaseModel):
    """Tool 4 (`view_cart`): inspect the authenticated user's current cart."""

    model_config = _STRICT_MCP_CONFIG


class MCPPreviewOrderInput(BaseModel):
    """Tool 5 (`preview_order`): preview cart totals, ETA, and mint a 5-min confirmation ID."""

    model_config = _STRICT_MCP_CONFIG

    delivery_address_id: uuid.UUID | None = Field(
        default=None,
        description="Optional owned delivery address UUID (defaults to user's default address).",
    )
    max_total_inr: StrictInt | None = Field(
        default=None,
        gt=0,
        le=10_000_000,
        description="Optional hard request-specific maximum payable order total in INR.",
    )


class MCPPlaceOrderInput(BaseModel):
    """Tool 6 (`place_order`): place an order using a backend-issued confirmation ID."""

    model_config = _STRICT_MCP_CONFIG

    confirmation_id: uuid.UUID = Field(
        description="Backend-generated single-use confirmation UUID returned by preview_order.",
    )
    high_value_ack: StrictBool = Field(
        default=False,
        description="Explicit secondary confirmation required when payable grand_total_inr exceeds Rs. 2,000.",
    )
    budget_override_ack: StrictBool = Field(
        default=False,
        description="Explicit acknowledgment required when payable grand_total_inr exceeds persistent profile budget_inr.",
    )


class MCPTrackOrderInput(BaseModel):
    """Tool 7 (`track_order`): track an owned order and its lifecycle events."""

    model_config = _STRICT_MCP_CONFIG

    order_id: uuid.UUID = Field(description="Order UUID owned by the authenticated user.")


class MCPCancelOrderInput(BaseModel):
    """Tool 8 (`cancel_order`): cancel an owned order in PLACED or ACCEPTED status."""

    model_config = _STRICT_MCP_CONFIG

    order_id: uuid.UUID = Field(description="Order UUID owned by the authenticated user.")
    reason: str | None = Field(
        default=None,
        min_length=1,
        max_length=250,
        description="Optional cancellation reason.",
    )

    @field_validator("reason", mode="after")
    @classmethod
    def _validate_reason(cls, value: str | None) -> str | None:
        return _clean_optional_text(value, "reason")
