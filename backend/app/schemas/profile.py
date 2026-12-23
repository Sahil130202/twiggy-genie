"""User preference profile and saved delivery address schemas."""

from datetime import datetime
import math
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.constants import normalize_allergen_tag, normalize_city
from app.schemas.auth import DietLiteral


class ProfileResponse(BaseModel):
    """Authenticated user preference profile."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str
    diet: DietLiteral
    allergens: list[str]
    unsupported_allergens: list[str]
    city: str
    budget_inr: int | None
    max_spice_level: int | None
    is_eval_user: bool
    updated_at: datetime


class ProfileUpdateRequest(BaseModel):
    """Partial update payload for PUT /api/profile.

    Omitted fields are preserved untouched (checked via model_fields_set).
    Nullable fields (budget_inr, max_spice_level) may be explicitly set to null to clear them.
    """

    model_config = ConfigDict(extra="forbid")

    full_name: str | None = Field(default=None, min_length=1, max_length=120)
    diet: DietLiteral | None = None
    allergens: list[str] | None = Field(default=None, max_length=30)
    unsupported_allergens: list[str] | None = Field(default=None, max_length=30)
    city: str | None = None
    budget_inr: int | None = Field(default=None, gt=0, le=1_000_000)
    max_spice_level: int | None = Field(default=None, ge=0, le=5)

    @field_validator("full_name", mode="after")
    @classmethod
    def _clean_full_name(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("full_name cannot be null.")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("full_name must not be blank.")
        return cleaned

    @field_validator("diet", mode="after")
    @classmethod
    def _non_null_diet(cls, value: DietLiteral | None) -> DietLiteral:
        if value is None:
            raise ValueError("diet cannot be null.")
        return value

    @field_validator("city", mode="after")
    @classmethod
    def _check_city(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("city cannot be null.")
        return normalize_city(value)

    @field_validator("allergens", "unsupported_allergens", mode="after")
    @classmethod
    def _check_allergen_lists(cls, values: list[str] | None) -> list[str]:
        if values is None:
            raise ValueError("allergen list cannot be null.")
        return [normalize_allergen_tag(v) for v in values]


def _validate_finite(value: float, field_name: str) -> float:
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be a finite number.")
    return value


class AddressCreateRequest(BaseModel):
    """Create saved delivery address payload."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=64)
    address_line: str = Field(min_length=1, max_length=300)
    city: str
    lat: float = Field(ge=-90.0, le=90.0)
    lng: float = Field(ge=-180.0, le=180.0)
    is_default: bool = False

    @field_validator("label", "address_line", mode="after")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned

    @field_validator("city", mode="after")
    @classmethod
    def _check_city(cls, value: str) -> str:
        return normalize_city(value)

    @field_validator("lat", mode="after")
    @classmethod
    def _finite_lat(cls, value: float) -> float:
        return _validate_finite(value, "lat")

    @field_validator("lng", mode="after")
    @classmethod
    def _finite_lng(cls, value: float) -> float:
        return _validate_finite(value, "lng")


class AddressUpdateRequest(BaseModel):
    """Partial update payload for PUT /api/profile/addresses/{address_id}."""

    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=64)
    address_line: str | None = Field(default=None, min_length=1, max_length=300)
    city: str | None = None
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    is_default: bool | None = None

    @field_validator("label", "address_line", mode="after")
    @classmethod
    def _non_blank(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("Field cannot be null.")
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned

    @field_validator("city", mode="after")
    @classmethod
    def _check_city(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("city cannot be null.")
        return normalize_city(value)

    @field_validator("lat", mode="after")
    @classmethod
    def _finite_lat(cls, value: float | None) -> float:
        if value is None:
            raise ValueError("lat cannot be null.")
        return _validate_finite(value, "lat")

    @field_validator("lng", mode="after")
    @classmethod
    def _finite_lng(cls, value: float | None) -> float:
        if value is None:
            raise ValueError("lng cannot be null.")
        return _validate_finite(value, "lng")

    @field_validator("is_default", mode="after")
    @classmethod
    def _non_null_default(cls, value: bool | None) -> bool:
        if value is None:
            raise ValueError("is_default cannot be null.")
        return value


class AddressResponse(BaseModel):
    """Saved delivery address response."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    label: str
    address_line: str
    city: str
    lat: float
    lng: float
    is_default: bool
    created_at: datetime


class AddressListResponse(BaseModel):
    """List of saved delivery addresses for the authenticated user."""

    addresses: list[AddressResponse]


class AddressDeleteResponse(BaseModel):
    """Result of deleting a saved delivery address."""

    deleted: bool = True
    deleted_address_id: uuid.UUID
    new_default_address_id: uuid.UUID | None = None
