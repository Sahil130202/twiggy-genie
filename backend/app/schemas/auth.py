"""Authentication request and response schemas."""

from datetime import datetime
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.constants import normalize_allergen_tag, normalize_city, normalize_email
from app.core.security import validate_password_policy

DietLiteral = Literal["veg", "jain", "eggetarian", "nonveg"]


class RegisterRequest(BaseModel):
    """User registration payload."""

    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    full_name: str = Field(min_length=1, max_length=120)
    diet: DietLiteral = "veg"
    allergens: list[str] = Field(default_factory=list, max_length=30)
    city: str
    budget_inr: int | None = Field(default=None, gt=0, le=1_000_000)
    max_spice_level: int | None = Field(default=None, ge=0, le=5)

    @field_validator("email", mode="after")
    @classmethod
    def _norm_email(cls, value: EmailStr) -> str:
        return normalize_email(str(value))

    @field_validator("password", mode="after")
    @classmethod
    def _check_password(cls, value: str) -> str:
        return validate_password_policy(value)

    @field_validator("full_name", mode="after")
    @classmethod
    def _clean_full_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Full name must not be blank.")
        return cleaned

    @field_validator("city", mode="after")
    @classmethod
    def _check_city(cls, value: str) -> str:
        return normalize_city(value)

    @field_validator("allergens", mode="after")
    @classmethod
    def _check_allergens(cls, values: list[str]) -> list[str]:
        return [normalize_allergen_tag(v) for v in values]


class LoginRequest(BaseModel):
    """Email/password login payload."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email", mode="after")
    @classmethod
    def _norm_email(cls, value: str) -> str:
        cleaned = normalize_email(value)
        if "@" not in cleaned or cleaned.startswith("@") or cleaned.endswith("@"):
            raise ValueError("Invalid email address format.")
        return cleaned


class UserResponse(BaseModel):
    """Sanitized authenticated user representation (never exposes password hash)."""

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
    created_at: datetime
    updated_at: datetime


class AuthTokenResponse(BaseModel):
    """Response returned on successful user registration or login."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    user: UserResponse


class LogoutResponse(BaseModel):
    """Response returned after server-side JWT revocation."""

    logged_out: bool = True
