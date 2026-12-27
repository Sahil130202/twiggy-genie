"""Authenticated conversation persistence, reload hydration & allergy consent API (M4A, F-11, F-15)."""

from datetime import datetime, timezone
import json
from typing import Any
import uuid

from fastapi import APIRouter, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.confirmation_gate import ConfirmationGate
from app.agent.constraint_tracker import ConstraintTracker
from app.api.deps import CurrentUserDep, DbSessionDep
from app.core.errors import AppError
from app.core.logging import redact_log_text
from app.mcp_server.audit import sanitize_tool_args
from app.models.conversation import Conversation, ConversationMessage, ToolAuditLog
from app.models.order import OrderConfirmation
from app.models.user import User
from app.schemas.chat import (
    ActiveConfirmationState,
    AllergenConsentRequest,
    AllergenConsentResponse,
    ConversationListResponse,
    ConversationMessageResponse,
    ConversationMessagesResponse,
    ConversationResponse,
    PendingAllergenConsentState,
)
from app.schemas.profile import ProfileUpdateRequest
from app.services.lifecycle_service import ClockFn, get_authoritative_utc_now
from app.services.profile_service import update_user_profile

router = APIRouter(prefix="/api/conversations", tags=["conversations"])

_tracker = ConstraintTracker()
_gate = ConfirmationGate()


def _get_clock(request: Request) -> ClockFn | None:
    return getattr(request.app.state, "clock", None)


def _extract_pending_allergen_consent(
    conv: Conversation,
) -> PendingAllergenConsentState | None:
    consent = _tracker.get_pending_allergen_consent(conv)
    if consent is None:
        return None
    pending = [str(a) for a in (consent.get("pending_allergens") or []) if str(a).strip()]
    if not pending:
        return None
    return PendingAllergenConsentState(
        status="PENDING_CONSENT",
        pending_allergens=pending,
        conversation_id=conv.id,
    )


async def _resolve_active_confirmation_state(
    session: AsyncSession,
    conv: Conversation,
    *,
    user_id: uuid.UUID,
    clock: ClockFn | None = None,
) -> ActiveConfirmationState | None:
    """Resolve live, backend-authoritative OrderConfirmation state using DB time (F-15).

    Never exposes `cart_snapshot_hash`.
    """
    gate_state = (
        conv.confirmation_gate_state
        if isinstance(conv.confirmation_gate_state, dict)
        else {}
    )
    candidate_cid: uuid.UUID | None = conv.active_confirmation_id
    if candidate_cid is None:
        raw_cid = gate_state.get("confirmation_id")
        if isinstance(raw_cid, str) and raw_cid.strip():
            try:
                candidate_cid = uuid.UUID(raw_cid.strip())
            except ValueError:
                candidate_cid = None

    if candidate_cid is None:
        return None

    confirmation = (
        await session.execute(
            select(OrderConfirmation).where(
                OrderConfirmation.id == candidate_cid,
                OrderConfirmation.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if confirmation is None:
        return None

    now_utc = await get_authoritative_utc_now(session, clock)
    expires_at_utc = (
        confirmation.expires_at.replace(tzinfo=timezone.utc)
        if confirmation.expires_at.tzinfo is None
        else confirmation.expires_at.astimezone(timezone.utc)
    )

    gate_status = str(gate_state.get("status") or "IDLE")
    effective_status = confirmation.status
    if effective_status == "PENDING" and now_utc > expires_at_utc:
        effective_status = "EXPIRED"

    stale_reason: str | None = None
    is_actionable = False
    if effective_status == "EXPIRED":
        stale_reason = "This order preview has expired. Please request a fresh preview."
    elif effective_status == "CONSUMED":
        stale_reason = "This order has already been placed."
    elif effective_status == "INVALIDATED" or gate_status == "INVALIDATED":
        effective_status = "INVALIDATED" if effective_status == "PENDING" else effective_status
        stale_reason = (
            "Your cart or preferences changed after this preview. Please request a fresh preview."
        )
    elif (
        effective_status == "PENDING"
        and conv.active_confirmation_id == confirmation.id
        and gate_status in {"AWAITING_CONFIRMATION", "AWAITING_SECONDARY_ACK", "CONFIRMED"}
    ):
        is_actionable = True
    else:
        stale_reason = "This order preview is no longer active. Please request a fresh preview."

    payload = (
        confirmation.snapshot_payload
        if isinstance(confirmation.snapshot_payload, dict)
        else {}
    )
    raw_items = payload.get("items") or gate_state.get("items") or []
    safe_items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for item in raw_items:
            if isinstance(item, dict):
                safe_items.append(
                    {
                        "dish_id": item.get("dish_id"),
                        "dish_name": item.get("dish_name"),
                        "quantity": item.get("quantity"),
                        "unit_price_inr": item.get("unit_price_inr"),
                        "line_total_inr": item.get("line_total_inr"),
                    }
                )

    raw_addr = payload.get("delivery_address") or gate_state.get("delivery_address")
    safe_addr: dict[str, Any] | None = None
    if isinstance(raw_addr, dict):
        safe_addr = {
            "id": raw_addr.get("id"),
            "label": raw_addr.get("label"),
            "city": raw_addr.get("city"),
        }

    hv_granted = bool(gate_state.get("high_value_ack_granted", False))
    budget_granted = bool(gate_state.get("budget_override_ack_granted", False))
    missing: list[str] = []
    if confirmation.requires_high_value_ack and not hv_granted:
        missing.append("high_value")
    if confirmation.requires_budget_override_ack and not budget_granted:
        missing.append("budget_override")

    return ActiveConfirmationState(
        confirmation_id=confirmation.id,
        status=effective_status,  # type: ignore[arg-type]
        is_actionable=is_actionable,
        stale_reason=stale_reason,
        restaurant_id=confirmation.restaurant_id,
        restaurant_name=str(
            payload.get("restaurant_name")
            or gate_state.get("restaurant_name")
            or confirmation.restaurant_id
        ),
        items=safe_items,
        subtotal_inr=confirmation.subtotal_inr,
        delivery_fee_inr=confirmation.delivery_fee_inr,
        tax_inr=confirmation.tax_inr,
        grand_total_inr=confirmation.grand_total_inr,
        eta_minutes=confirmation.eta_minutes,
        delivery_address=safe_addr,
        profile_budget_inr=payload.get("profile_budget_inr"),
        request_max_total_inr=confirmation.request_max_total_inr,
        requires_high_value_ack=confirmation.requires_high_value_ack,
        requires_budget_override_ack=confirmation.requires_budget_override_ack,
        high_value_ack_granted=hv_granted,
        budget_override_ack_granted=budget_granted,
        secondary_confirmation_required=(
            is_actionable and gate_status == "AWAITING_SECONDARY_ACK" and bool(missing)
        ),
        missing_acknowledgments=missing,
        expires_at=expires_at_utc,
        server_now=now_utc,
    )


def _to_conversation_response(
    conv: Conversation,
    *,
    active_confirmation: ActiveConfirmationState | None = None,
) -> ConversationResponse:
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
        active_confirmation=active_confirmation,
        pending_allergen_consent=_extract_pending_allergen_consent(conv),
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


def _strip_internal_tool_content_fields(role: str, content: str) -> str:
    """Never expose `cart_snapshot_hash` or secrets in persisted tool message history (F-15, F-17)."""
    if role != "tool":
        return content
    try:
        parsed = json.loads(content)
    except (ValueError, TypeError):
        return redact_log_text(content)

    def _clean(node: Any) -> Any:
        if isinstance(node, dict):
            return {
                k: _clean(v)
                for k, v in node.items()
                if str(k).lower() not in {"cart_snapshot_hash", "snapshot_hash"}
            }
        if isinstance(node, list):
            return [_clean(item) for item in node]
        if isinstance(node, str):
            return redact_log_text(node)
        return node

    return json.dumps(_clean(parsed), ensure_ascii=True)


def _to_message_response(msg: ConversationMessage) -> ConversationMessageResponse:
    raw_meta = msg.message_metadata if isinstance(msg.message_metadata, dict) else {}
    return ConversationMessageResponse(
        id=msg.id,
        conversation_id=msg.conversation_id,
        turn_id=msg.turn_id,
        role=msg.role,
        content=_strip_internal_tool_content_fields(msg.role, msg.content),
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
    request: Request,
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> ConversationResponse:
    """Retrieve one owned conversation with live confirmation & allergy-consent state; 404 on cross-user."""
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
    active_conf = await _resolve_active_confirmation_state(
        session, conv, user_id=current_user.id, clock=_get_clock(request)
    )
    return _to_conversation_response(conv, active_confirmation=active_conf)


@router.get("/{conversation_id}/messages", response_model=ConversationMessagesResponse)
async def list_conversation_messages(
    conversation_id: uuid.UUID,
    request: Request,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> ConversationMessagesResponse:
    """Retrieve paginated chronological messages + authoritative confirmation/consent state."""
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
    active_conf = await _resolve_active_confirmation_state(
        session, conv, user_id=current_user.id, clock=_get_clock(request)
    )
    messages = [_to_message_response(row) for row in rows]
    return ConversationMessagesResponse(
        conversation_id=conv.id,
        messages=messages,
        total_count=total_count,
        limit=limit,
        offset=offset,
        has_more=(offset + len(messages) < total_count),
        active_confirmation=active_conf,
        pending_allergen_consent=_extract_pending_allergen_consent(conv),
    )


@router.post(
    "/{conversation_id}/allergen-consent",
    response_model=AllergenConsentResponse,
    status_code=status.HTTP_200_OK,
)
async def resolve_conversation_allergen_consent(
    conversation_id: uuid.UUID,
    payload: AllergenConsentRequest,
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> AllergenConsentResponse:
    """Explicitly accept or decline persisting conversation-disclosed unsupported allergens (F-11).

    Binds consent strictly to the exact pending allergen(s) and owned conversation.
    On `accept`, delegates to `profile_service.update_user_profile` (locking `users`
    and atomically invalidating any `PENDING` `order_confirmations`).
    On `decline`, preserves `conversation.active_unsupported_allergens` for this
    conversation only without modifying `users.unsupported_allergens`.
    """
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

    pending_record = _tracker.get_pending_allergen_consent(conv)
    if pending_record is None:
        raise AppError(
            code="NO_PENDING_ALLERGEN_CONSENT",
            message="There is no pending allergen persistence request in this conversation.",
            status_code=status.HTTP_409_CONFLICT,
        )

    expected_allergens = sorted(
        {str(a) for a in (pending_record.get("pending_allergens") or []) if str(a).strip()}
    )
    if sorted(payload.allergens) != expected_allergens:
        raise AppError(
            code="ALLERGEN_CONSENT_MISMATCH",
            message="Requested allergens do not match the pending consent for this conversation.",
            status_code=status.HTTP_409_CONFLICT,
            details={"pending_allergens": expected_allergens},
        )

    user_id = current_user.id
    # Release read snapshot before entering profile_service's `users FOR UPDATE` transaction.
    await session.rollback()

    updated_profile_unsupported: list[str]
    if payload.decision == "accept":
        live_user = (
            await session.execute(select(User).where(User.id == user_id))
        ).scalar_one()
        merged_unsupported = sorted(
            set(live_user.unsupported_allergens or []) | set(expected_allergens)
        )
        updated_user = await update_user_profile(
            session,
            live_user,
            ProfileUpdateRequest(unsupported_allergens=merged_unsupported),
        )
        updated_profile_unsupported = list(updated_user.unsupported_allergens or [])
    else:
        live_user = (
            await session.execute(select(User).where(User.id == user_id))
        ).scalar_one()
        updated_profile_unsupported = list(live_user.unsupported_allergens or [])

    locked_conv = (
        await session.execute(
            select(Conversation)
            .where(
                Conversation.id == conversation_id,
                Conversation.user_id == user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()

    _tracker.resolve_allergen_consent_state(
        conversation=locked_conv,
        decision="ACCEPTED" if payload.decision == "accept" else "DECLINED",
    )
    if payload.decision == "accept" and locked_conv.active_confirmation_id is not None:
        _gate.invalidate(
            conversation=locked_conv,
            reason="PROFILE_ALLERGENS_UPDATED",
        )
    locked_conv.updated_at = datetime.now(timezone.utc)

    session.add(
        ToolAuditLog(
            user_id=user_id,
            conversation_id=conversation_id,
            channel="rest",
            tool_name=f"allergen_consent_{payload.decision}",
            args_redacted=sanitize_tool_args({"allergens": expected_allergens}),
            outcome_code="ACCEPTED" if payload.decision == "accept" else "DECLINED",
            latency_ms=0,
        )
    )
    await session.commit()

    return AllergenConsentResponse(
        conversation_id=conversation_id,
        decision=payload.decision,
        allergens=expected_allergens,
        profile_unsupported_allergens=updated_profile_unsupported,
        conversation_unsupported_allergens=list(
            locked_conv.active_unsupported_allergens or []
        ),
        pending_allergen_consent=_extract_pending_allergen_consent(locked_conv),
    )
