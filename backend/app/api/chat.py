"""Authenticated SSE streaming Genie chat endpoint (`POST /api/chat/stream`)."""

import asyncio
from collections.abc import AsyncIterator
import uuid

from fastapi import APIRouter, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app.agent.orchestrator import GenieOrchestrator
from app.agent.providers.base import LLMProvider, LLMProviderError
from app.agent.providers.factory import create_llm_provider
from app.api.deps import CurrentUserDep, DbSessionDep, SettingsDep
from app.core.errors import AppError
from app.core.security import extract_bearer_token
from app.models.conversation import Conversation
from app.schemas.chat import ChatStreamRequest

router = APIRouter(prefix="/api/chat", tags=["chat"])


def _resolve_llm_provider(request: Request) -> LLMProvider:
    """Resolve app-injected LLM provider (e.g. test MockLLMProvider) or configured provider."""
    override = getattr(request.app.state, "llm_provider", None)
    if override is not None:
        return override
    return create_llm_provider(request.app.state.settings)


@router.post("/stream")
async def stream_chat(
    payload: ChatStreamRequest,
    request: Request,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
) -> StreamingResponse:
    """Stream Genie's MCP-backed natural-language response as Server-Sent Events."""
    bearer_token = extract_bearer_token(request.headers.get("authorization"))

    # Resolve or create the owned conversation BEFORE starting the SSE stream so
    # cross-user or missing conversation IDs cleanly return HTTP 404 JSON.
    conversation_id: uuid.UUID
    if payload.conversation_id is not None:
        conv = (
            await session.execute(
                select(Conversation).where(
                    Conversation.id == payload.conversation_id,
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
        conversation_id = conv.id
    else:
        new_conv = Conversation(user_id=current_user.id)
        session.add(new_conv)
        await session.commit()
        conversation_id = new_conv.id

    try:
        provider = _resolve_llm_provider(request)
    except LLMProviderError as exc:
        raise AppError(
            code=exc.code,
            message=exc.message,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from None
    orchestrator = GenieOrchestrator(
        fastapi_app=request.app,
        settings=settings,
        session_factory=request.app.state.session_factory,
        provider=provider,
    )

    async def _event_stream() -> AsyncIterator[str]:
        try:
            async for sse_event in orchestrator.stream_turn(
                user_id=current_user.id,
                bearer_token=bearer_token,
                conversation_id=conversation_id,
                user_message=payload.message,
            ):
                if await request.is_disconnected():
                    break
                yield sse_event.encode()
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Conversation-Id": str(conversation_id),
        },
    )
