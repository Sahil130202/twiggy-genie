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
from app.api.deps import SettingsDep
from app.core.errors import AppError
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import extract_bearer_token, resolve_authenticated_user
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
    settings: SettingsDep,
) -> StreamingResponse:
    """Stream Genie's MCP-backed natural-language response as Server-Sent Events.

    Authenticates the caller and resolves/creates the owned conversation inside a
    short-lived DB session that is closed BEFORE `StreamingResponse` starts so
    active SSE streams never hold pooled connections or leave idle-in-transaction
    sessions open while waiting on LLM/MCP I/O (F-18).
    """
    bearer_token = extract_bearer_token(request.headers.get("authorization"))

    # Resolve live user + owned conversation in a bounded DB session that exits
    # completely before StreamingResponse begins.
    user_id: uuid.UUID
    conversation_id: uuid.UUID
    session_factory = request.app.state.session_factory
    async with session_factory() as session:
        user = await resolve_authenticated_user(bearer_token, session, settings)
        user_id = user.id

        # Enforce per-user chat rate limit before creating conversations or invoking LLM (F-07).
        chat_limiter: SlidingWindowRateLimiter = request.app.state.chat_user_rate_limiter
        try:
            chat_limiter.check_or_raise(f"chat:user:{user_id}")
        except AppError:
            await session.rollback()
            raise

        if payload.conversation_id is not None:
            conv_id = (
                await session.execute(
                    select(Conversation.id).where(
                        Conversation.id == payload.conversation_id,
                        Conversation.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            # Explicitly end the read-only transaction before closing the session.
            await session.rollback()
            if conv_id is None:
                raise AppError(
                    code="RESOURCE_NOT_FOUND",
                    message="Conversation not found.",
                    status_code=status.HTTP_404_NOT_FOUND,
                )
            conversation_id = conv_id
        else:
            new_conv = Conversation(user_id=user_id)
            session.add(new_conv)
            await session.commit()
            conversation_id = new_conv.id

    user_message = payload.message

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
        session_factory=session_factory,
        provider=provider,
    )

    async def _event_stream() -> AsyncIterator[str]:
        try:
            async for sse_event in orchestrator.stream_turn(
                user_id=user_id,
                bearer_token=bearer_token,
                conversation_id=conversation_id,
                user_message=user_message,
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
