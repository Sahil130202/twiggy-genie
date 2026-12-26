"""Authenticated conversation persistence & history API endpoints (M4A)."""

import uuid

from fastapi import APIRouter, Query, status
from sqlalchemy import func, select

from app.api.deps import CurrentUserDep, DbSessionDep
from app.core.errors import AppError
from app.mcp_server.audit import sanitize_tool_args
from app.models.conversation import Conversation, ConversationMessage
from app.schemas.chat import (
    ConversationListResponse,
    ConversationMessageResponse,
    ConversationMessagesResponse,
    ConversationResponse,
)

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


def _to_conversation_response(conv: Conversation) -> ConversationResponse:
    gate_state = (
        conv.confirmation_gate_state
        if isinstance(conv.confirmation_gate_state, dict)
        else {}
    )
    return ConversationResponse(
        id=conv.id,
        active_max_total_inr=conv.active_max_total_inr,
        active_unsupported_allergens=list(conv.active_unsupported_allergens or []),
        active_confirmation_id=conv.active_confirmation_id,
        confirmation_gate_status=str(gate_state.get("status") or "IDLE"),
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


def _to_message_response(msg: ConversationMessage) -> ConversationMessageResponse:
    raw_meta = msg.message_metadata if isinstance(msg.message_metadata, dict) else {}
    return ConversationMessageResponse(
        id=msg.id,
        conversation_id=msg.conversation_id,
        turn_id=msg.turn_id,
        role=msg.role,
        content=msg.content,
        metadata=sanitize_tool_args(raw_meta),
        created_at=msg.created_at,
    )


@router.post(
    "",
    response_model=ConversationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_conversation(
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> ConversationResponse:
    """Create a new Genie conversation owned by the authenticated user."""
    conv = Conversation(user_id=current_user.id)
    session.add(conv)
    await session.commit()
    await session.refresh(conv)
    return _to_conversation_response(conv)


@router.get("", response_model=ConversationListResponse)
async def list_conversations(
    current_user: CurrentUserDep,
    session: DbSessionDep,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ConversationListResponse:
    """List paginated conversations belonging strictly to the authenticated user."""
    total_count = int(
        (
            await session.execute(
                select(func.count(Conversation.id)).where(
                    Conversation.user_id == current_user.id
                )
            )
        ).scalar_one()
    )
    rows = (
        await session.execute(
            select(Conversation)
            .where(Conversation.user_id == current_user.id)
            .order_by(
                Conversation.updated_at.desc(),
                Conversation.created_at.desc(),
                Conversation.id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    items = [_to_conversation_response(row) for row in rows]
    return ConversationListResponse(
        conversations=items,
        total_count=total_count,
        limit=limit,
        offset=offset,
        has_more=(offset + len(items) < total_count),
    )


@router.get("/{conversation_id}", response_model=ConversationResponse)
async def get_conversation(
    conversation_id: uuid.UUID,
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> ConversationResponse:
    """Retrieve one owned conversation; returns 404 for cross-user or missing IDs."""
    conv = (
        await session.execute(
            select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.user_id == current_user.id,
            )
        )
    ).scalar_one_or_none()
    if conv is None:
        raise AppError(
            code="RESOURCE_NOT_FOUND",
            message="Conversation not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    return _to_conversation_response(conv)


@router.get("/{conversation_id}/messages", response_model=ConversationMessagesResponse)
async def list_conversation_messages(
    conversation_id: uuid.UUID,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> ConversationMessagesResponse:
    """Retrieve paginated chronological messages for an owned conversation (404 on cross-user)."""
    conv = (
        await session.execute(
            select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.user_id == current_user.id,
            )
        )
    ).scalar_one_or_none()
    if conv is None:
        raise AppError(
            code="RESOURCE_NOT_FOUND",
            message="Conversation not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    total_count = int(
        (
            await session.execute(
                select(func.count(ConversationMessage.id)).where(
                    ConversationMessage.conversation_id == conv.id,
                    ConversationMessage.role != "system",
                )
            )
        ).scalar_one()
    )
    rows = (
        await session.execute(
            select(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == conv.id,
                ConversationMessage.role != "system",
            )
            .order_by(
                ConversationMessage.created_at.asc(),
                ConversationMessage.id.asc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    messages = [_to_message_response(row) for row in rows]
    return ConversationMessagesResponse(
        conversation_id=conv.id,
        messages=messages,
        total_count=total_count,
        limit=limit,
        offset=offset,
        has_more=(offset + len(messages) < total_count),
    )
