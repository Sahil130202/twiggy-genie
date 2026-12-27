"""Shared conversation-scoped constraint resolution across REST, MCP, and Genie (F-11, F-12).

Strict conversation-binding semantics:
- When `conversation_id` is explicitly provided: verifies `Conversation.user_id == user.id`
  (404 `RESOURCE_NOT_FOUND` on nonexistent or cross-user IDs) and returns THAT exact
  conversation's active spending cap and active unsupported allergens unioned with the
  user's permanent profile restrictions.
- When `conversation_id` is omitted (`None`): NEVER infers conversation context from the
  user's latest conversation. Uses permanent profile restrictions (`users.unsupported_allergens`)
  only so an explicit "Keep for this chat only" decline never leaks into unrelated REST/MCP
  requests or new conversations.
"""

from dataclasses import dataclass
from types import SimpleNamespace
import uuid

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.conversation import Conversation
from app.models.user import User


@dataclass(frozen=True, slots=True)
class ResolvedConversationConstraints:
    """Resolved server-authoritative constraints for a user + optional explicit conversation."""

    conversation_id: uuid.UUID | None
    active_max_total_inr: int | None
    conversation_unsupported_allergens: tuple[str, ...]
    effective_unsupported_allergens: tuple[str, ...]
    effective_user: User | SimpleNamespace


def build_effective_safety_user(
    user: User,
    extra_unsupported_allergens: list[str] | tuple[str, ...],
) -> User | SimpleNamespace:
    """Return a safety-assessment user view unioning profile + conversation unsupported allergens."""
    merged = sorted(
        set(user.unsupported_allergens or []) | set(extra_unsupported_allergens or [])
    )
    if merged == sorted(user.unsupported_allergens or []):
        return user
    return SimpleNamespace(
        id=user.id,
        diet=user.diet,
        allergens=list(user.allergens or []),
        unsupported_allergens=merged,
        city=user.city,
        budget_inr=user.budget_inr,
        max_spice_level=user.max_spice_level,
    )


async def resolve_conversation_constraints(
    session: AsyncSession,
    user: User,
    *,
    conversation_id: uuid.UUID | None,
) -> ResolvedConversationConstraints:
    """Load owned conversation constraints strictly when `conversation_id` is supplied.

    Never infers conversation context from the latest conversation when `conversation_id`
    is `None`: requests without a conversation use permanent profile restrictions only.
    """
    if conversation_id is None:
        permanent = tuple(sorted(set(user.unsupported_allergens or [])))
        return ResolvedConversationConstraints(
            conversation_id=None,
            active_max_total_inr=None,
            conversation_unsupported_allergens=(),
            effective_unsupported_allergens=permanent,
            effective_user=user,
        )

    conv = (
        await session.execute(
            select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if conv is None:
        raise AppError(
            code="RESOURCE_NOT_FOUND",
            message="Conversation not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    conv_unsupported = tuple(sorted(set(conv.active_unsupported_allergens or [])))
    effective_unsupported = tuple(
        sorted(set(user.unsupported_allergens or []) | set(conv_unsupported))
    )
    effective_user = build_effective_safety_user(user, conv_unsupported)

    return ResolvedConversationConstraints(
        conversation_id=conv.id,
        active_max_total_inr=conv.active_max_total_inr,
        conversation_unsupported_allergens=conv_unsupported,
        effective_unsupported_allergens=effective_unsupported,
        effective_user=effective_user,
    )
