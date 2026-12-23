"""Unit tests for ConfirmationGate (same-turn block, ambiguity, high-value & budget acks)."""

import uuid

from app.agent.confirmation_gate import ConfirmationGate
from app.models.conversation import Conversation


def _make_conversation() -> Conversation:
    return Conversation(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        active_max_total_inr=None,
        active_unsupported_allergens=[],
        confirmation_gate_state={},
    )


def _preview_payload(
    *,
    confirmation_id: uuid.UUID,
    grand_total_inr: int = 368,
    profile_budget_inr: int | None = 500,
    requires_high_value_ack: bool = False,
    requires_budget_override_ack: bool = False,
) -> dict[str, object]:
    return {
        "confirmation_id": str(confirmation_id),
        "restaurant_id": "R049",
        "restaurant_name": "Test Kitchen",
        "subtotal_inr": grand_total_inr,
        "delivery_fee_inr": 0,
        "tax_inr": 0,
        "grand_total_inr": grand_total_inr,
        "eta_minutes": 25,
        "profile_budget_inr": profile_budget_inr,
        "request_max_total_inr": None,
        "requires_high_value_ack": requires_high_value_ack,
        "requires_budget_override_ack": requires_budget_override_ack,
        "expires_at": "2026-12-23T12:00:00Z",
        "items": [],
    }


def test_same_turn_place_order_is_hard_blocked_and_next_turn_confirm_unlocks() -> None:
    """Preview + place_order in the same turn is blocked; subsequent explicit turn unlocks."""
    gate = ConfirmationGate()
    conv = _make_conversation()
    cid = uuid.uuid4()
    turn_preview = uuid.uuid4()
    turn_confirm = uuid.uuid4()

    # Before preview, even an explicit "yes" cannot unlock place_order.
    pre_eval = gate.evaluate_user_turn(
        conversation=conv, current_turn_id=turn_preview, user_message="Yes, place the order"
    )
    assert pre_eval.explicit_confirmation is False
    pre_decision = gate.authorize_place_order(
        conversation=conv,
        current_turn_id=turn_preview,
        llm_arguments={"confirmation_id": str(cid)},
    )
    assert pre_decision.allowed is False
    assert pre_decision.error_code == "CONFIRMATION_REQUIRED"

    # Record preview in turn_preview.
    gate.record_preview(
        conversation=conv,
        turn_id=turn_preview,
        preview_payload=_preview_payload(confirmation_id=cid),
    )

    # Same-turn place_order MUST be hard-blocked!
    same_turn = gate.authorize_place_order(
        conversation=conv,
        current_turn_id=turn_preview,
        llm_arguments={"confirmation_id": str(cid)},
    )
    assert same_turn.allowed is False
    assert same_turn.error_code == "CONFIRMATION_SAME_TURN_BLOCKED"

    # Forged confirmation_id on next turn MUST be blocked!
    gate.evaluate_user_turn(
        conversation=conv,
        current_turn_id=turn_confirm,
        user_message="Yes, confirm and place the order.",
    )
    forged = gate.authorize_place_order(
        conversation=conv,
        current_turn_id=turn_confirm,
        llm_arguments={"confirmation_id": str(uuid.uuid4())},
    )
    assert forged.allowed is False
    assert forged.error_code == "CONFIRMATION_ID_MISMATCH"

    # Exact backend confirmation_id on confirmed next turn succeeds with sanitized args.
    ok = gate.authorize_place_order(
        conversation=conv,
        current_turn_id=turn_confirm,
        llm_arguments={
            "confirmation_id": str(cid),
            "high_value_ack": True,  # LLM cannot arbitrarily flip unused flags either
            "budget_override_ack": True,
        },
    )
    assert ok.allowed is True
    assert ok.sanitized_args == {
        "confirmation_id": str(cid),
        "high_value_ack": False,
        "budget_override_ack": False,
    }


def test_ambiguous_or_modifying_reply_blocks_place_order() -> None:
    """'Looks good, but change the quantity' must NOT confirm order placement."""
    gate = ConfirmationGate()
    conv = _make_conversation()
    cid = uuid.uuid4()

    gate.record_preview(
        conversation=conv,
        turn_id=uuid.uuid4(),
        preview_payload=_preview_payload(confirmation_id=cid),
    )

    turn_ambiguous = uuid.uuid4()
    ev = gate.evaluate_user_turn(
        conversation=conv,
        current_turn_id=turn_ambiguous,
        user_message="Looks good, but change the quantity to 2.",
    )
    assert ev.explicit_confirmation is False
    assert ev.ambiguous_or_modifying is True

    decision = gate.authorize_place_order(
        conversation=conv,
        current_turn_id=turn_ambiguous,
        llm_arguments={"confirmation_id": str(cid)},
    )
    assert decision.allowed is False
    assert decision.error_code == "CONFIRMATION_AMBIGUOUS"


def test_high_value_and_budget_override_simultaneous_acknowledgments() -> None:
    """LLM cannot silently set ack flags; both high-value and profile-budget acks require user confirmation."""
    gate = ConfirmationGate()
    conv = _make_conversation()
    cid = uuid.uuid4()

    gate.record_preview(
        conversation=conv,
        turn_id=uuid.uuid4(),
        preview_payload=_preview_payload(
            confirmation_id=cid,
            grand_total_inr=2415,
            profile_budget_inr=500,
            requires_high_value_ack=True,
            requires_budget_override_ack=True,
        ),
    )

    # Turn 2: generic "Yes" without acknowledging high-value or budget override.
    turn_2 = uuid.uuid4()
    ev2 = gate.evaluate_user_turn(
        conversation=conv,
        current_turn_id=turn_2,
        user_message="Yes",
    )
    assert ev2.status == "AWAITING_SECONDARY_ACK"
    assert set(ev2.missing_acknowledgments) == {"high_value", "budget_override"}
    assert ev2.secondary_prompt_message is not None

    # Compromised LLM attempts to silently pass both ack flags True -> HARD BLOCKED!
    blocked = gate.authorize_place_order(
        conversation=conv,
        current_turn_id=turn_2,
        llm_arguments={
            "confirmation_id": str(cid),
            "high_value_ack": True,
            "budget_override_ack": True,
        },
    )
    assert blocked.allowed is False
    assert blocked.error_code == "HIGH_VALUE_ACK_REQUIRED"

    # Turn 3: user confirms after dedicated secondary prompt covering both warnings.
    turn_3 = uuid.uuid4()
    ev3 = gate.evaluate_user_turn(
        conversation=conv,
        current_turn_id=turn_3,
        user_message="Yes, I confirm both warnings and want to place the order.",
    )
    assert ev3.status == "CONFIRMED"
    assert ev3.high_value_ack_granted is True
    assert ev3.budget_override_ack_granted is True

    allowed = gate.authorize_place_order(
        conversation=conv,
        current_turn_id=turn_3,
        llm_arguments={
            "confirmation_id": str(cid),
            "high_value_ack": False,  # Backend gate sets authoritative user-granted flags
            "budget_override_ack": False,
        },
    )
    assert allowed.allowed is True
    assert allowed.sanitized_args == {
        "confirmation_id": str(cid),
        "high_value_ack": True,
        "budget_override_ack": True,
    }


def test_partial_acknowledgment_only_grants_acknowledged_warning() -> None:
    """Acknowledging only high-value still blocks until profile-budget override is acknowledged."""
    gate = ConfirmationGate()
    conv = _make_conversation()
    cid = uuid.uuid4()

    gate.record_preview(
        conversation=conv,
        turn_id=uuid.uuid4(),
        preview_payload=_preview_payload(
            confirmation_id=cid,
            grand_total_inr=2415,
            profile_budget_inr=500,
            requires_high_value_ack=True,
            requires_budget_override_ack=True,
        ),
    )

    turn_2 = uuid.uuid4()
    ev2 = gate.evaluate_user_turn(
        conversation=conv,
        current_turn_id=turn_2,
        user_message="Yes, I confirm the high-value order over ₹2,000.",
    )
    assert ev2.high_value_ack_granted is True
    assert ev2.budget_override_ack_granted is False
    assert ev2.missing_acknowledgments == ("budget_override",)

    blocked = gate.authorize_place_order(
        conversation=conv,
        current_turn_id=turn_2,
        llm_arguments={
            "confirmation_id": str(cid),
            "high_value_ack": True,
            "budget_override_ack": True,
        },
    )
    assert blocked.allowed is False
    assert blocked.error_code == "BUDGET_OVERRIDE_ACK_REQUIRED"


def test_cart_invalidation_clears_active_confirmation() -> None:
    """Cart mutation invalidates pending confirmation gate state."""
    gate = ConfirmationGate()
    conv = _make_conversation()
    cid = uuid.uuid4()

    gate.record_preview(
        conversation=conv,
        turn_id=uuid.uuid4(),
        preview_payload=_preview_payload(confirmation_id=cid),
    )
    gate.invalidate(conversation=conv, reason="CART_MODIFIED")
    assert conv.active_confirmation_id is None
    assert conv.confirmation_gate_state["status"] == "INVALIDATED"
    decision = gate.authorize_place_order(
        conversation=conv,
        current_turn_id=uuid.uuid4(),
        llm_arguments={"confirmation_id": str(cid)},
    )
    assert decision.allowed is False
    assert decision.error_code == "CONFIRMATION_REQUIRED"
