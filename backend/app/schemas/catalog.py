"""Catalog search and restaurant menu request/response schemas."""

import math
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.constants import normalize_city
from app.schemas.auth import DietLiteral
from app.services.eta_service import CoordinateSource
from app.services.safety_service import AllergenStatus

DishVegTypeLiteral = Literal["veg", "egg", "nonveg"]


def _validate_optional_non_blank(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank.")
    return cleaned


class RestaurantSearchParams(BaseModel):
    """Validated query parameters for GET /api/restaurants.

    Rejects unknown parameters (such as caller-supplied `user_id` or raw lat/lng)
    with HTTP 422 via `extra="forbid"`.
    """

    model_config = ConfigDict(extra="forbid")

    city: str | None = None
    cuisine: str | None = Field(default=None, min_length=1, max_length=64)
    diet: DietLiteral | None = None
    max_dish_price: int | None = Field(default=None, gt=0, le=1_000_000)
    min_rating: float | None = Field(default=None, ge=0.0, le=5.0)
    max_eta_minutes: int | None = Field(default=None, gt=0, le=600)
    min_spice: int | None = Field(default=None, ge=0, le=5)
    max_spice: int | None = Field(default=None, ge=0, le=5)
    only_open: bool = True
    query: str | None = Field(default=None, min_length=1, max_length=120)
    delivery_address_id: uuid.UUID | None = None
    conversation_id: uuid.UUID | None = None
    limit: int = Field(default=20, ge=1, le=120)

    @field_validator("city", mode="after")
    @classmethod
    def _check_city(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_city(value)

    @field_validator("cuisine", mode="after")
    @classmethod
    def _check_cuisine(cls, value: str | None) -> str | None:
        return _validate_optional_non_blank(value, "cuisine")

    @field_validator("query", mode="after")
    @classmethod
    def _check_query(cls, value: str | None) -> str | None:
        return _validate_optional_non_blank(value, "query")

    @field_validator("min_rating", mode="after")
    @classmethod
    def _check_finite_rating(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("min_rating must be a finite number.")
        return value

    @model_validator(mode="after")
    def _check_spice_bounds(self) -> "RestaurantSearchParams":
        if (
            self.min_spice is not None
            and self.max_spice is not None
            and self.min_spice > self.max_spice
        ):
            raise ValueError("min_spice must be less than or equal to max_spice.")
        return self


class RestaurantMenuParams(BaseModel):
    """Validated optional query parameters for GET /api/restaurants/{restaurant_id}/menu."""

    model_config = ConfigDict(extra="forbid")

    delivery_address_id: uuid.UUID | None = None
    conversation_id: uuid.UUID | None = None
    only_safe: bool = False
    query: str | None = Field(default=None, min_length=1, max_length=120)
    max_dish_price: int | None = Field(default=None, gt=0, le=1_000_000)
    min_spice: int | None = Field(default=None, ge=0, le=5)
    max_spice: int | None = Field(default=None, ge=0, le=5)

    @field_validator("query", mode="after")
    @classmethod
    def _check_query(cls, value: str | None) -> str | None:
        return _validate_optional_non_blank(value, "query")

    @model_validator(mode="after")
    def _check_spice_bounds(self) -> "RestaurantMenuParams":
        if (
            self.min_spice is not None
            and self.max_spice is not None
            and self.min_spice > self.max_spice
        ):
            raise ValueError("min_spice must be less than or equal to max_spice.")
        return self


class AppliedSearchFilters(BaseModel):
    """Echoes the effective server-enforced search filters (never loosens user diet)."""

    city: str
    cuisine: str | None = None
    effective_diet: DietLiteral
    max_dish_price: int | None = None
    min_rating: float | None = None
    max_eta_minutes: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    only_open: bool
    query: str | None = None
    eta_coordinate_source: CoordinateSource


class RestaurantSummaryResponse(BaseModel):
    """Restaurant search result with explicit per-dish safety and availability counts.

    Never represents an entire restaurant as safe merely because a subset of its
    dishes are safe for the user.
    """

    id: str
    name: str
    city: str
    cuisine: str
    description: str
    rating: float
    open_hours: str
    is_open: bool
    price_band: int
    estimated_eta_minutes: int
    travel_minutes: int
    available_dish_count: int
    safe_dish_count: int
    matching_safe_dish_count: int


class RestaurantSearchResponse(BaseModel):
    """Response envelope for GET /api/restaurants."""

    restaurants: list[RestaurantSummaryResponse]
    total: int
    applied_filters: AppliedSearchFilters


class MenuRestaurantResponse(BaseModel):
    """Authoritative restaurant metadata returned with a menu."""

    id: str
    name: str
    city: str
    cuisine: str
    description: str
    rating: float
    open_hours: str
    is_open: bool
    price_band: int
    travel_minutes: int
    eta_coordinate_source: CoordinateSource
    available_dish_count: int
    safe_dish_count: int
    closed_notice: str | None = None


class MenuDishResponse(BaseModel):
    """Authoritative dataset dish fields paired with per-user safety assessment and ETA.

    Note: The source dataset has no dish-level `description` or `ingredients` field;
    only authoritative dataset columns plus server-computed fields are returned.
    """

    id: str
    restaurant_id: str
    name: str
    veg_type: DishVegTypeLiteral
    jain_friendly: bool | None
    spice_level: int
    allergens: list[str] | None
    price: int
    prep_minutes: int
    rating: float
    is_available: bool
    is_orderable: bool
    eta_minutes: int
    safe_for_user: bool
    diet_compatible: bool
    allergen_status: AllergenStatus
    matched_allergens: list[str]
    unsupported_allergens: list[str]
    reason_code: str | None


class RestaurantMenuResponse(BaseModel):
    """Response envelope for GET /api/restaurants/{restaurant_id}/menu."""

    restaurant: MenuRestaurantResponse
    dishes: list[MenuDishResponse]
    total_dishes: int
