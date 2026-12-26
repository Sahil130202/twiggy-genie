"""Strict Pydantic v2 schemas for Genie conversations and SSE chat streaming."""

from datetime import datetime
from typing import Any
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator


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


class ConversationResponse(BaseModel):
    """Authenticated user's persisted conversation summary."""

    id: uuid.UUID
    active_max_total_inr: int | None
    active_unsupported_allergens: list[str]
    active_confirmation_id: uuid.UUID | None
    confirmation_gate_status: str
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
