"""ConfirmationGate: backend-persisted, multi-turn order confirmation state machine.

Prevents the LLM from placing orders without explicit user confirmation:
- Hard-blocks `place_order` in the same user turn as `preview_order`.
- Requires a separate subsequent user turn with unambiguous confirmation.
- Rejects ambiguous/modifying replies (e.g. "looks good, but change the quantity")
  and unprompted confirmations when no active preview exists.
- Enforces explicit user acknowledgment for high-value (> Rs. 2,000) and
  persistent profile-budget (> users.budget_inr) overrides, including when both
  apply simultaneously, without letting the LLM silently set ack flags.
- Persists state in PostgreSQL `conversations` (`last_preview_turn_id`,
  `active_confirmation_id`, `confirmation_gate_state`) so restarts or LLM
  provider switches never weaken confirmation enforcement.
"""

from dataclasses import dataclass
import re
from typing import Any
import uuid

from app.models.conversation import Conversation

_MODIFICATION_OR_HESITATION_RE = re.compile(
    r"(?i)(?:\?|"
    r"\b(?:but|however|except|wait|hold\s+on|actually|instead|change|modify|update|"
    r"add|remove|delete|replace|swap|cancel|never\s*mind|not\s+yet|don't|do\s+not|"
    r"dont|stop|different|extra|without|make\s+it|"
    r"(?:one|two|some|\d+)\s+more|more\s+(?:items?|dishes?|options?|food|quantity)|"
    r"(?:less|fewer)\s+(?:items?|dishes?|quantity|spice|spicy))\b|"
    r"(?:^|\s)no\b)"
)

_POSITIVE_CONFIRMATION_RE = re.compile(
    r"(?i)(?:^|\b)(?:"
    r"yes(?:\s*,?\s*(?:please|confirm|confirmed|go\s+ahead|proceed|place(?:\s+the)?\s+order|order\s+it|book\s+it|do\s+it|i\s+confirm|i\s+acknowledge|override|approve))?|"
    r"(?:please\s+)?(?:confirm|confirmed)(?:\s+(?:and\s+)?(?:place|order|proceed|it|the\s+order|high|budget))?|"
    r"(?:please\s+)?place(?:\s+the)?\s+order|"
    r"go\s+ahead(?:\s+and\s+(?:place|order|proceed))?|"
    r"proceed(?:\s+with(?:\s+the)?\s+order)?|"
    r"i\s+(?:confirm|approve|acknowledge)|"
    r"approved?|"
    r"order\s+it|"
    r"book\s+it|"
    r"looks\s+good\s*,?\s*(?:place(?:\s+it|\s+the\s+order)|go\s+ahead|proceed|confirm)"
    r")(?:\b|$)"
)

_HIGH_VALUE_ACK_CUE_RE = re.compile(
    r"(?i)\b(?:high[\s\-]*value|over\s*(?:₹|rs\.?|inr)?\s*2,?000|above\s*(?:₹|rs\.?|inr)?\s*2,?000|"
    r"exceed(?:s|ing)?\s*(?:₹|rs\.?|inr)?\s*2,?000|large\s+order|both\s+warnings?|all\s+warnings?|"
    r"secondary\s+confirmation|extra\s+confirmation)\b"
)

_BUDGET_OVERRIDE_ACK_CUE_RE = re.compile(
    r"(?i)\b(?:budget|override|exceed(?:s|ing)?\s+(?:my\s+)?(?:profile\s+)?budget|"
    r"over\s+(?:my\s+)?(?:profile\s+)?budget|above\s+(?:my\s+)?(?:profile\s+)?budget|"
    r"both\s+warnings?|all\s+warnings?)\b"
)


@dataclass(frozen=True, slots=True)
class GateTurnEvaluation:
    """Result of evaluating a user message against any active preview gate."""

    status: str
    explicit_confirmation: bool
    ambiguous_or_modifying: bool
    high_value_ack_granted: bool
    budget_override_ack_granted: bool
    missing_acknowledgments: tuple[str, ...]
    secondary_prompt_message: str | None


@dataclass(frozen=True, slots=True)
class PlaceOrderDecision:
    """Authoritative decision returned before `place_order` can reach `/mcp`."""

    allowed: bool
    sanitized_args: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    details: dict[str, Any] | None = None


def _read_state(conversation: Conversation) -> dict[str, Any]:
    raw = conversation.confirmation_gate_state
    return dict(raw) if isinstance(raw, dict) else {}


def _write_state(conversation: Conversation, state: dict[str, Any]) -> None:
    # Always assign a fresh dict so SQLAlchemy JSONB dirty tracking persists it.
    conversation.confirmation_gate_state = dict(state)


_ALLERGEN_PROFILE_SAVE_RE = re.compile(
    r"(?i)\b(?:"
    r"save\s+(?:this|that|it|the|[a-z0-9_\-\s]{1,40})\s+to\s+(?:my\s+)?profile|"
    r"add\s+(?:this|that|it|the|[a-z0-9_\-\s]{1,40})\s+to\s+(?:my\s+)?profile|"
    r"persist\s+(?:this|that|it|[a-z0-9_\-\s]{1,40})\s+(?:allerg(?:y|ies|en|ens)|to\s+(?:my\s+)?profile)|"
    r"remember\s+(?:my\s+)?(?:[a-z0-9_\-\s]{1,30}\s+)?allerg(?:y|ies)\s+(?:permanently|in\s+(?:my\s+)?profile)"
    r")\b"
)


class ConfirmationGate:
    """PostgreSQL-backed confirmation gate for two-step and secondary order approvals."""

    def is_explicit_confirmation(self, text: str) -> tuple[bool, bool]:
        """Classify user text into `(is_clear_confirmation, is_ambiguous_or_modifying)`."""
        cleaned = text.strip()
        if not cleaned:
            return False, False
        # Strictly separate allergy-profile consent phrasing from order confirmation (F-11).
        if _ALLERGEN_PROFILE_SAVE_RE.search(cleaned):
            return False, False
        if _MODIFICATION_OR_HESITATION_RE.search(cleaned):
            return False, True
        if _POSITIVE_CONFIRMATION_RE.search(cleaned):
            return True, False
        return False, False

    def record_preview(
        self,
        *,
        conversation: Conversation,
        turn_id: uuid.UUID,
        preview_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist a newly issued backend preview confirmation in PostgreSQL."""
        raw_cid = str(preview_payload.get("confirmation_id") or "").strip()
        confirmation_uuid = uuid.UUID(raw_cid)

        requires_hv = bool(preview_payload.get("requires_high_value_ack", False))
        requires_budget = bool(preview_payload.get("requires_budget_override_ack", False))

        raw_items = preview_payload.get("items") or []
        summary_items: list[dict[str, Any]] = []
        if isinstance(raw_items, list):
            for item in raw_items:
                if isinstance(item, dict):
                    summary_items.append(
                        {
                            "dish_id": item.get("dish_id"),
                            "dish_name": item.get("dish_name"),
                            "quantity": item.get("quantity"),
                            "unit_price_inr": item.get("unit_price_inr"),
                            "line_total_inr": item.get("line_total_inr"),
                        }
                    )

        addr = preview_payload.get("delivery_address")
        addr_summary: dict[str, Any] = {}
        if isinstance(addr, dict):
            addr_summary = {
                "id": addr.get("id"),
                "label": addr.get("label"),
                "city": addr.get("city"),
            }

        existing_state = _read_state(conversation)
        preserved_allergen_consent = existing_state.get("allergen_consent")

        state: dict[str, Any] = {
            "status": "AWAITING_CONFIRMATION",
            "preview_turn_id": str(turn_id),
            "confirmation_id": str(confirmation_uuid),
            "restaurant_id": preview_payload.get("restaurant_id"),
            "restaurant_name": preview_payload.get("restaurant_name"),
            "grand_total_inr": preview_payload.get("grand_total_inr"),
            "subtotal_inr": preview_payload.get("subtotal_inr"),
            "delivery_fee_inr": preview_payload.get("delivery_fee_inr", 0),
            "tax_inr": preview_payload.get("tax_inr", 0),
            "eta_minutes": preview_payload.get("eta_minutes"),
            "profile_budget_inr": preview_payload.get("profile_budget_inr"),
            "request_max_total_inr": preview_payload.get("request_max_total_inr"),
            "requires_high_value_ack": requires_hv,
            "requires_budget_override_ack": requires_budget,
            "high_value_ack_granted": False,
            "budget_override_ack_granted": False,
            "secondary_prompted_for": [],
            "expires_at": preview_payload.get("expires_at"),
            "delivery_address": addr_summary,
            "items": summary_items,
            "last_evaluated_turn_id": str(turn_id),
            "last_turn_ambiguous": False,
        }
        if isinstance(preserved_allergen_consent, dict):
            state["allergen_consent"] = dict(preserved_allergen_consent)
        conversation.last_preview_turn_id = turn_id
        conversation.active_confirmation_id = confirmation_uuid
        _write_state(conversation, state)
        return state

    def invalidate(
        self,
        *,
        conversation: Conversation,
        reason: str,
    ) -> None:
        """Invalidate any active confirmation gate state (e.g. cart modified or expired)."""
        state = _read_state(conversation)
        if state:
            state["status"] = "INVALIDATED"
            state["invalidation_reason"] = reason
            state["high_value_ack_granted"] = False
            state["budget_override_ack_granted"] = False
            _write_state(conversation, state)
        conversation.active_confirmation_id = None

    def mark_completed(
        self,
        *,
        conversation: Conversation,
        order_id: str | None = None,
    ) -> None:
        """Mark the active confirmation consumed after `place_order` succeeds."""
        state = _read_state(conversation)
        state["status"] = "COMPLETED"
        if order_id is not None:
            state["order_id"] = order_id
        _write_state(conversation, state)
        conversation.active_confirmation_id = None

    def evaluate_user_turn(
        self,
        *,
        conversation: Conversation,
        current_turn_id: uuid.UUID,
        user_message: str,
    ) -> GateTurnEvaluation:
        """Evaluate a new user message against an existing pending preview."""
        state = _read_state(conversation)
        status_val = str(state.get("status") or "IDLE")
        active_cid = conversation.active_confirmation_id

        if (
            active_cid is None
            or status_val not in {"AWAITING_CONFIRMATION", "AWAITING_SECONDARY_ACK", "CONFIRMED"}
        ):
            return GateTurnEvaluation(
                status=status_val,
                explicit_confirmation=False,
                ambiguous_or_modifying=False,
                high_value_ack_granted=False,
                budget_override_ack_granted=False,
                missing_acknowledgments=(),
                secondary_prompt_message=None,
            )

        # Never treat the same turn as preview_order as a confirmation turn.
        if conversation.last_preview_turn_id == current_turn_id:
            return GateTurnEvaluation(
                status=status_val,
                explicit_confirmation=False,
                ambiguous_or_modifying=False,
                high_value_ack_granted=bool(state.get("high_value_ack_granted", False)),
                budget_override_ack_granted=bool(
                    state.get("budget_override_ack_granted", False)
                ),
                missing_acknowledgments=self._missing_acks(state),
                secondary_prompt_message=None,
            )

        is_confirm, is_ambiguous = self.is_explicit_confirmation(user_message)
        state["last_evaluated_turn_id"] = str(current_turn_id)
        state["last_turn_ambiguous"] = is_ambiguous

        if not is_confirm:
            _write_state(conversation, state)
            return GateTurnEvaluation(
                status=status_val,
                explicit_confirmation=False,
                ambiguous_or_modifying=is_ambiguous,
                high_value_ack_granted=bool(state.get("high_value_ack_granted", False)),
                budget_override_ack_granted=bool(
                    state.get("budget_override_ack_granted", False)
                ),
                missing_acknowledgments=self._missing_acks(state),
                secondary_prompt_message=None,
            )

        requires_hv = bool(state.get("requires_high_value_ack", False))
        requires_budget = bool(state.get("requires_budget_override_ack", False))
        hv_granted = bool(state.get("high_value_ack_granted", False))
        budget_granted = bool(state.get("budget_override_ack_granted", False))
        prompted_for = set(state.get("secondary_prompted_for") or [])

        explicit_hv_cue = bool(_HIGH_VALUE_ACK_CUE_RE.search(user_message))
        explicit_budget_cue = bool(_BUDGET_OVERRIDE_ACK_CUE_RE.search(user_message))
        total_inr = state.get("grand_total_inr")
        mentions_exact_total = (
            isinstance(total_inr, int)
            and (str(total_inr) in user_message or f"{total_inr:,}" in user_message)
        )

        if status_val == "AWAITING_SECONDARY_ACK":
            # User is explicitly confirming after the dedicated secondary warning turn.
            if requires_hv and (
                "high_value" in prompted_for or explicit_hv_cue or mentions_exact_total
            ):
                hv_granted = True
            if requires_budget and (
                "budget_override" in prompted_for or explicit_budget_cue
            ):
                budget_granted = True
        else:
            # First confirmation turn after preview_order.
            if requires_hv and (explicit_hv_cue or mentions_exact_total):
                hv_granted = True
            if requires_budget and explicit_budget_cue:
                budget_granted = True

        state["high_value_ack_granted"] = hv_granted
        state["budget_override_ack_granted"] = budget_granted

        missing = self._missing_acks(state)
        secondary_prompt: str | None = None
        if missing:
            state["status"] = "AWAITING_SECONDARY_ACK"
            state["secondary_prompted_for"] = sorted(prompted_for | set(missing))
            secondary_prompt = self._build_secondary_prompt(state, missing)
        else:
            state["status"] = "CONFIRMED"
            state["confirmed_turn_id"] = str(current_turn_id)

        _write_state(conversation, state)
        return GateTurnEvaluation(
            status=state["status"],
            explicit_confirmation=True,
            ambiguous_or_modifying=False,
            high_value_ack_granted=hv_granted,
            budget_override_ack_granted=budget_granted,
            missing_acknowledgments=missing,
            secondary_prompt_message=secondary_prompt,
        )

    def authorize_place_order(
        self,
        *,
        conversation: Conversation,
        current_turn_id: uuid.UUID,
        llm_arguments: dict[str, Any],
    ) -> PlaceOrderDecision:
        """Strictly authorize (or hard-block) a `place_order` tool call before `/mcp`."""
        state = _read_state(conversation)
        status_val = str(state.get("status") or "IDLE")
        active_cid = conversation.active_confirmation_id

        # 1. Hard-block same-turn preview_order + place_order.
        if (
            conversation.last_preview_turn_id is not None
            and conversation.last_preview_turn_id == current_turn_id
        ):
            return PlaceOrderDecision(
                allowed=False,
                error_code="CONFIRMATION_SAME_TURN_BLOCKED",
                error_message=(
                    "Cannot call place_order in the same user turn as preview_order. "
                    "Present the order preview to the user and wait for explicit confirmation in a subsequent turn."
                ),
            )

        # 2. Require an active backend-generated confirmation_id.
        if active_cid is None or status_val in {"IDLE", "INVALIDATED", "COMPLETED"}:
            return PlaceOrderDecision(
                allowed=False,
                error_code="CONFIRMATION_REQUIRED",
                error_message=(
                    "Order placement requires an active backend preview_order confirmation "
                    "followed by explicit user confirmation in a subsequent turn."
                ),
            )

        # 3. Block LLM confirmation_id forgery/mismatch.
        provided_cid_raw = str(llm_arguments.get("confirmation_id") or "").strip()
        if not provided_cid_raw:
            return PlaceOrderDecision(
                allowed=False,
                error_code="CONFIRMATION_ID_MISSING",
                error_message="place_order requires the backend-issued confirmation_id.",
            )
        try:
            provided_cid = uuid.UUID(provided_cid_raw)
        except ValueError:
            return PlaceOrderDecision(
                allowed=False,
                error_code="CONFIRMATION_ID_INVALID",
                error_message="Provided confirmation_id is not a valid UUID.",
            )
        if provided_cid != active_cid:
            return PlaceOrderDecision(
                allowed=False,
                error_code="CONFIRMATION_ID_MISMATCH",
                error_message=(
                    "Provided confirmation_id does not match the active backend preview confirmation."
                ),
            )

        # 4. Require explicit confirmation (reject ambiguous or unconfirmed turns).
        if state.get("last_turn_ambiguous") is True:
            return PlaceOrderDecision(
                allowed=False,
                error_code="CONFIRMATION_AMBIGUOUS",
                error_message=(
                    "The user's message was ambiguous or requested changes. "
                    "Resolve the changes and obtain clear confirmation before placing the order."
                ),
            )

        requires_hv = bool(state.get("requires_high_value_ack", False))
        requires_budget = bool(state.get("requires_budget_override_ack", False))
        hv_granted = bool(state.get("high_value_ack_granted", False))
        budget_granted = bool(state.get("budget_override_ack_granted", False))

        # 5. Block silent LLM flag flipping when user has NOT explicitly acknowledged.
        if requires_hv and not hv_granted:
            state["status"] = "AWAITING_SECONDARY_ACK"
            prompted = set(state.get("secondary_prompted_for") or [])
            prompted.add("high_value")
            if requires_budget and not budget_granted:
                prompted.add("budget_override")
            state["secondary_prompted_for"] = sorted(prompted)
            _write_state(conversation, state)
            return PlaceOrderDecision(
                allowed=False,
                error_code="HIGH_VALUE_ACK_REQUIRED",
                error_message=(
                    "This high-value order exceeds ₹2,000 and requires explicit secondary user "
                    "confirmation before place_order can execute."
                ),
                details={
                    "grand_total_inr": state.get("grand_total_inr"),
                    "requires_high_value_ack": True,
                    "requires_budget_override_ack": requires_budget,
                },
            )

        if requires_budget and not budget_granted:
            state["status"] = "AWAITING_SECONDARY_ACK"
            prompted = set(state.get("secondary_prompted_for") or [])
            prompted.add("budget_override")
            state["secondary_prompted_for"] = sorted(prompted)
            _write_state(conversation, state)
            return PlaceOrderDecision(
                allowed=False,
                error_code="BUDGET_OVERRIDE_ACK_REQUIRED",
                error_message=(
                    "This order exceeds the user's persistent profile budget and requires explicit "
                    "budget-override acknowledgment before place_order can execute."
                ),
                details={
                    "grand_total_inr": state.get("grand_total_inr"),
                    "profile_budget_inr": state.get("profile_budget_inr"),
                    "requires_budget_override_ack": True,
                },
            )

        if status_val != "CONFIRMED":
            return PlaceOrderDecision(
                allowed=False,
                error_code="CONFIRMATION_REQUIRED",
                error_message=(
                    "Explicit user confirmation is required before invoking place_order."
                ),
            )

        # Authoritative arguments derived strictly from backend gate state (never LLM flags).
        return PlaceOrderDecision(
            allowed=True,
            sanitized_args={
                "confirmation_id": str(active_cid),
                "high_value_ack": bool(requires_hv and hv_granted),
                "budget_override_ack": bool(requires_budget and budget_granted),
            },
        )

    def _missing_acks(self, state: dict[str, Any]) -> tuple[str, ...]:
        missing: list[str] = []
        if bool(state.get("requires_high_value_ack", False)) and not bool(
            state.get("high_value_ack_granted", False)
        ):
            missing.append("high_value")
        if bool(state.get("requires_budget_override_ack", False)) and not bool(
            state.get("budget_override_ack_granted", False)
        ):
            missing.append("budget_override")
        return tuple(missing)

    def _build_secondary_prompt(
        self,
        state: dict[str, Any],
        missing: tuple[str, ...],
    ) -> str:
        total = state.get("grand_total_inr")
        profile_budget = state.get("profile_budget_inr")
        parts: list[str] = []
        if "high_value" in missing:
            parts.append(
                f"this is a high-value order totaling ₹{total} (over ₹2,000)"
            )
        if "budget_override" in missing:
            parts.append(
                f"the total (₹{total}) exceeds your saved profile budget of ₹{profile_budget}"
            )
        joined = " and ".join(parts)
        return (
            f"Before I place your order, please explicitly confirm that {joined}. "
            "Reply clearly to confirm proceeding."
        )
