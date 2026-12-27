"""Strict Pydantic v2 schemas for Genie conversations and SSE chat streaming."""

from datetime import datetime
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.constants import normalize_allergen_tag


class ChatStreamRequest(BaseModel):
    """Input schema for `POST /api/chat/stream` rejecting arbitrary override fields."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: uuid.UUID | None = Field(
        default=None,
        description="Optional existing conversation UUID owned by the authenticated user.",
    )
    message: str = Field(
        min_length=1,
        max_length=4000,
        description="User's natural-language message to Genie.",
    )

    @field_validator("message", mode="after")
    @classmethod
    def _validate_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("message must not be blank.")
        return cleaned


class ActiveConfirmationState(BaseModel):
    """Backend-authoritative confirmation state for browser reload hydration (F-15).

    Never exposes `cart_snapshot_hash`.
    """

    confirmation_id: uuid.UUID
    status: Literal["PENDING", "CONSUMED", "EXPIRED", "INVALIDATED"]
    is_actionable: bool
    stale_reason: str | None = None
    restaurant_id: str
    restaurant_name: str
    items: list[dict[str, Any]]
    subtotal_inr: int
    delivery_fee_inr: int
    tax_inr: int
    grand_total_inr: int
    eta_minutes: int
    delivery_address: dict[str, Any] | None = None
    profile_budget_inr: int | None = None
    request_max_total_inr: int | None = None
    requires_high_value_ack: bool
    requires_budget_override_ack: bool
    high_value_ack_granted: bool
    budget_override_ack_granted: bool
    secondary_confirmation_required: bool
    missing_acknowledgments: list[str]
    expires_at: datetime
    server_now: datetime


class PendingAllergenConsentState(BaseModel):
    """Backend-authoritative pending unsupported-allergen consent state (F-11)."""

    status: Literal["PENDING_CONSENT", "ACCEPTED", "DECLINED"]
    pending_allergens: list[str]
    conversation_id: uuid.UUID


class AllergenConsentRequest(BaseModel):
    """Explicit user consent payload for `POST /api/conversations/{id}/allergen-consent` (F-11)."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["accept", "decline"]
    allergens: list[str] = Field(min_length=1, max_length=20)

    @field_validator("allergens", mode="after")
    @classmethod
    def _normalize_allergens(cls, values: list[str]) -> list[str]:
        normalized = sorted({normalize_allergen_tag(v) for v in values})
        if not normalized:
            raise ValueError("At least one allergen must be specified.")
        return normalized


class AllergenConsentResponse(BaseModel):
    """Response confirming explicit F-11 allergy consent resolution."""

    conversation_id: uuid.UUID
    decision: Literal["accept", "decline"]
    allergens: list[str]
    profile_unsupported_allergens: list[str]
    conversation_unsupported_allergens: list[str]
    pending_allergen_consent: PendingAllergenConsentState | None = None


class ConversationResponse(BaseModel):
    """Authenticated user's persisted conversation summary."""

    id: uuid.UUID
    active_max_total_inr: int | None
    active_unsupported_allergens: list[str]
    active_confirmation_id: uuid.UUID | None
    confirmation_gate_status: str
    active_confirmation: ActiveConfirmationState | None = None
    pending_allergen_consent: PendingAllergenConsentState | None = None
    created_at: datetime
    updated_at: datetime


class ConversationListResponse(BaseModel):
    """Paginated/ordered list of conversations owned by the authenticated user."""

    conversations: list[ConversationResponse]
    total_count: int
    limit: int = 50
    offset: int = 0
    has_more: bool = False


class ConversationMessageResponse(BaseModel):
    """Single persisted message inside an owned conversation."""

    id: uuid.UUID
    conversation_id: uuid.UUID
    turn_id: uuid.UUID
    role: str
    content: str
    metadata: dict[str, Any]
    created_at: datetime


class ConversationMessagesResponse(BaseModel):
    """Paginated chronological transcript of messages for an owned conversation."""

    conversation_id: uuid.UUID
    messages: list[ConversationMessageResponse]
    total_count: int
    limit: int = 100
    offset: int = 0
    has_more: bool = False
    active_confirmation: ActiveConfirmationState | None = None
    pending_allergen_consent: PendingAllergenConsentState | None = None
