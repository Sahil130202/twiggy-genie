"""Shared conversation-scoped constraint resolution across REST, MCP, and Genie (F-11, F-12).

Ensures newly disclosed unsupported allergens and request-specific spending caps
recorded on `conversations` are enforced consistently across catalog, cart,
order preview, order placement, and snapshot hashing—without silently mutating
the user's permanent profile (`users.unsupported_allergens`).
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
    """Resolved server-authoritative constraints for a user + optional conversation."""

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
    fallback_to_latest: bool = True,
) -> ResolvedConversationConstraints:
    """Load owned conversation constraints with strict cross-user ownership checks.

    Rules:
    - When `conversation_id` is explicitly provided: verifies `Conversation.user_id == user.id`
      and raises 404 `RESOURCE_NOT_FOUND` on nonexistent or cross-user IDs.
    - When `conversation_id` is omitted and `fallback_to_latest=True`: resolves the user's
      most recently updated conversation (`updated_at DESC, created_at DESC, id DESC`) so
      direct REST/MCP calls cannot bypass active restrictions from the current conversation,
      while opening a brand-new conversation (newer `updated_at`, empty `active_unsupported_allergens`)
      inherits permanently saved profile restrictions only.
    """
    conv: Conversation | None = None
    if conversation_id is not None:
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
    elif fallback_to_latest:
        conv = (
            await session.execute(
                select(Conversation)
                .where(Conversation.user_id == user.id)
                .order_by(
                    Conversation.updated_at.desc(),
                    Conversation.created_at.desc(),
                    Conversation.id.desc(),
                )
                .limit(1)
            )
        ).scalar_one_or_none()

    conv_unsupported = tuple(
        sorted(set(conv.active_unsupported_allergens or [])) if conv is not None else ()
    )
    effective_unsupported = tuple(
        sorted(set(user.unsupported_allergens or []) | set(conv_unsupported))
    )
    effective_user = build_effective_safety_user(user, conv_unsupported)

    return ResolvedConversationConstraints(
        conversation_id=conv.id if conv is not None else None,
        active_max_total_inr=conv.active_max_total_inr if conv is not None else None,
        conversation_unsupported_allergens=conv_unsupported,
        effective_unsupported_allergens=effective_unsupported,
        effective_user=effective_user,
    )
