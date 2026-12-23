"""Schemas for the mandatory POST /api/eval/token evaluator provisioning endpoint."""

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.constants import normalize_allergen_tag, normalize_city
from app.schemas.auth import DietLiteral


class EvalTokenRequest(BaseModel):
    """Unauthenticated evaluator user-provisioning contract.

    Uses extra="forbid" so caller-supplied user_id or undocumented properties
    fail strictly with HTTP 422.
    """

    model_config = ConfigDict(extra="forbid")

    diet: DietLiteral
    allergens: list[str] = Field(default_factory=list, max_length=30)
    city: str
    budget: int | None = Field(default=None, gt=0, le=1_000_000)

    @field_validator("city", mode="after")
    @classmethod
    def _check_city(cls, value: str) -> str:
        return normalize_city(value)

    @field_validator("allergens", mode="after")
    @classmethod
    def _check_allergens(cls, values: list[str]) -> list[str]:
        return [normalize_allergen_tag(v) for v in values]


class EvalTokenResponse(BaseModel):
    """Exact required JSON response contract for POST /api/eval/token."""

    token: str
