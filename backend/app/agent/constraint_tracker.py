"""ConstraintTracker: PostgreSQL-persisted request spending caps & unsupported allergens.

The LLM context window is NEVER authoritative for spending caps or allergy
restrictions. This module deterministically parses unambiguous INR budget caps,
explicit cap revisions, ambiguous revision attempts, and unsupported allergen
disclosures, persists them on `conversations`, and injects/enforces them before
every commerce tool call.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import re
from typing import Any

from app.core.constants import (
    SUPPORTED_ALLERGENS,
    normalize_allergen_tag,
    partition_allergens,
)
from app.models.conversation import Conversation
from app.models.user import User

_MAX_ALLOWED_CAP_INR = 10_000_000

# Explicit numeric spending-cap patterns (deterministic primary parser).
# Carefully excludes time/quantity/rating/spice units like "under 30 mins" or "Make it 2".
_DISALLOWED_UNIT_LOOKAHEAD = (
    r"(?!\s*(?:min|mins|minute|minutes|hr|hrs|hour|hours|sec|secs|seconds|"
    r"km|kms|m|star|stars|rating|ratings|spice|level|items?|plates?|pieces?|"
    r"bowls?|orders?|people|persons|guests|x)\b)"
)

_CURRENCY_PREFIX = r"(?:₹|rs\.?|inr)\s*"
_CURRENCY_SUFFIX = r"\s*(?:₹|rs\.?|inr|rupees?|bucks)"
_AMOUNT = r"(\d{1,3}(?:,\d{3})+|\d{2,7})"

_CAP_WITH_CURRENCY_RE = re.compile(
    rf"(?i)\b(?:under|below|within|max(?:imum)?|at\s+most|no\s+more\s+than|"
    rf"not\s+more\s+than|less\s+than|up\s+to|cap(?:\s+at|\s+of|\s+to)?|"
    rf"limit(?:\s+at|\s+of|\s+to)?|budget(?:\s+of|\s+is|\s+at|\s+to)?|"
    rf"(?:don't|do\s+not|dont|never|not)\s+(?:want\s+to\s+|wanna\s+)?spend\s+(?:more\s+than|over|above)|"
    rf"spend(?:\s+no\s+more\s+than|\s+under|\s+below|\s+up\s+to|\s+at\s+most)?|"
    rf"keep(?:\s+the)?(?:\s+(?:order|cart|bill|total))?\s+(?:under|below|within|at\s+or\s+below|below\s+or\s+at))\s+"
    rf"(?:(?:around|about|strictly|my\s+(?:limit|budget|cap)\s+(?:to|at))\s+)?"
    rf"(?:{_CURRENCY_PREFIX}{_AMOUNT}|{_AMOUNT}{_CURRENCY_SUFFIX})",
)

_EXPLICIT_REVISION_RE = re.compile(
    rf"(?i)\b(?:actually|instead|ok(?:ay)?|fine|please)?[,\s]*"
    rf"(?:increase|raise|bump|change|update|set|make|revise|move|lower|reduce)\s+"
    rf"(?:my\s+|the\s+)?(?:spending\s+|order\s+|cart\s+|total\s+)?(?:budget|limit|cap|max(?:imum)?(?:\s+total)?)\s+"
    rf"(?:to|at)\s+(?:{_CURRENCY_PREFIX})?{_AMOUNT}(?:{_CURRENCY_SUFFIX})?{_DISALLOWED_UNIT_LOOKAHEAD}",
)

_BUDGET_KEYWORD_NUMBER_RE = re.compile(
    rf"(?i)\b(?:my\s+|the\s+)?(?:spending\s+|order\s+|total\s+)?(?:budget|limit|cap|max(?:imum)?\s+total)\s*"
    rf"(?:is(?:\s+now)?|of|:|=|to|at)?\s*(?:{_CURRENCY_PREFIX})?{_AMOUNT}(?:{_CURRENCY_SUFFIX})?{_DISALLOWED_UNIT_LOOKAHEAD}",
)

_UNDER_WORD_NUMBER_RE = re.compile(
    rf"(?i)\b(?:under|below|within|no\s+more\s+than|not\s+more\s+than|at\s+most|up\s+to)\s+"
    rf"{_AMOUNT}{_DISALLOWED_UNIT_LOOKAHEAD}\b",
)

# Ambiguous budget revision / removal phrases WITHOUT a concrete numeric replacement.
_AMBIGUOUS_BUDGET_REVISION_RE = re.compile(
    r"(?i)\b(?:"
    r"(?:ignore|forget|drop|remove|clear|skip|cancel|disregard|lift|remove)\s+"
    r"(?:my\s+|the\s+)?(?:previous\s+|old\s+|earlier\s+|current\s+)?(?:budget|limit|cap|spending\s+limit)|"
    r"(?:no|never\s*mind(?:\s+the)?)\s+(?:budget|spending\s+limit|cap)\b|"
    r"(?:increase|raise|bump|change|update|adjust|lift)\s+(?:my\s+|the\s+)?(?:previous\s+)?(?:budget|limit|cap|spending\s+limit)\b|"
    r"spend\s+more\s+than\s+(?:my\s+|the\s+)?(?:budget|limit|cap)\b"
    r")"
)

# Natural-language allergy / intolerance disclosure extractor.
_ALLERGY_PHRASE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\b(?:i\s+am|i'm|im|we\s+are|also)?\s*(?:severely\s+|highly\s+)?allergic\s+to\s+([a-zA-Z0-9,\s&/\-]+?)(?:[.!?;]|\b(?:please|so|and\s+i|but|can\s+you|find|order|get|show|recommend|want|need|under|below|with|in)\b|$)"
    ),
    re.compile(
        r"(?i)\b(?:have|with)\s+(?:a\s+|an\s+)?(?:severe\s+)?([a-zA-Z0-9,\s&/\-]+?)\s+allerg(?:y|ies)\b"
    ),
    re.compile(
        r"(?i)\b(?:severe\s+)?allerg(?:y|ies)\s+to\s+([a-zA-Z0-9,\s&/\-]+?)(?:[.!?;]|\b(?:please|so|and\s+i|but|can\s+you|find|order|get|show|recommend|want|need|under|below|with|in)\b|$)"
    ),
    re.compile(
        r"(?i)\bintolerant\s+to\s+([a-zA-Z0-9,\s&/\-]+?)(?:[.!?;]|\b(?:please|so|and\s+i|but|can\s+you|find|order|get|show|recommend|want|need|under|below|with|in)\b|$)"
    ),
)

_ALLERGEN_STOP_WORDS: frozenset[str] = frozenset(
    {
        "food",
        "foods",
        "dish",
        "dishes",
        "item",
        "items",
        "anything",
        "something",
        "any",
        "all",
        "a",
        "an",
        "the",
        "my",
        "very",
        "really",
        "severe",
        "mild",
        "strong",
        "some",
    }
)

_ALLERGEN_SYNONYMS: dict[str, str] = {
    "peanuts": "peanut",
    "groundnut": "peanut",
    "groundnuts": "peanut",
    "eggs": "egg",
    "milk": "dairy",
    "lactose": "dairy",
    "cheese": "dairy",
    "wheat": "gluten",
    "soya": "soy",
    "soybean": "soy",
    "soybeans": "soy",
    "tree_nuts": "tree_nut",
    "treenut": "tree_nut",
    "treenuts": "tree_nut",
    "almond": "tree_nut",
    "almonds": "tree_nut",
    "cashew": "tree_nut",
    "cashews": "tree_nut",
    "walnut": "tree_nut",
    "walnuts": "tree_nut",
    "pistachio": "tree_nut",
    "pistachios": "tree_nut",
    "shrimp": "shellfish",
    "prawn": "shellfish",
    "prawns": "shellfish",
    "crab": "shellfish",
    "lobster": "shellfish",
}


def _parse_int_amount(raw: str | None) -> int | None:
    if not raw:
        return None
    digits = raw.replace(",", "").strip()
    if not digits.isdigit():
        return None
    val = int(digits)
    if val <= 0 or val > _MAX_ALLOWED_CAP_INR:
        return None
    return val


@dataclass(frozen=True, slots=True)
class ExtractedConstraints:
    """Result of parsing a single user turn before/after persistence."""

    detected_max_total_inr: int | None
    is_explicit_revision: bool
    ambiguous_budget_revision: bool
    detected_supported_allergens: tuple[str, ...]
    detected_unsupported_allergens: tuple[str, ...]
    active_max_total_inr: int | None
    active_unsupported_allergens: tuple[str, ...]
    clarification_required: bool
    clarification_message: str | None


@dataclass(frozen=True, slots=True)
class ToolConstraintOutcome:
    """Authoritative arguments or fail-closed block produced for a tool call."""

    allowed: bool
    arguments: dict[str, Any]
    block_code: str | None = None
    block_message: str | None = None
    block_details: dict[str, Any] | None = None


OptionalLLMExtractor = Callable[[str, int | None], int | None]


class ConstraintTracker:
    """Hybrid deterministic + backend-validated constraint tracker bound to PostgreSQL."""

    def extract_spending_cap(self, text: str) -> tuple[int | None, bool]:
        """Deterministically extract `(cap_inr, is_explicit_revision)` from user text."""
        # 1. Explicit revision phrasing ("Actually, make my limit ₹500", "increase my budget to 600")
        rev_match = _EXPLICIT_REVISION_RE.search(text)
        if rev_match:
            val = _parse_int_amount(rev_match.group(1))
            if val is not None:
                return val, True

        # 2. Explicit currency + spending preposition ("under ₹300", "keep total below 500 rupees")
        curr_match = _CAP_WITH_CURRENCY_RE.search(text)
        if curr_match:
            val = _parse_int_amount(curr_match.group(1) or curr_match.group(2))
            if val is not None:
                return val, True

        # 3. Budget/limit/cap keyword + numeric value ("budget 400", "my limit is 500")
        kw_match = _BUDGET_KEYWORD_NUMBER_RE.search(text)
        if kw_match:
            val = _parse_int_amount(kw_match.group(1))
            if val is not None:
                return val, True

        # 4. Bare "under/below/at most <amount>" (only when >= 50 INR and not a time/qty unit)
        bare_match = _UNDER_WORD_NUMBER_RE.search(text)
        if bare_match:
            val = _parse_int_amount(bare_match.group(1))
            if val is not None and val >= 50:
                return val, False

        return None, False

    def is_ambiguous_budget_revision(self, text: str, detected_cap: int | None) -> bool:
        """True when user tries to change/drop the spending cap without a clear INR amount."""
        if detected_cap is not None:
            return False
        return bool(_AMBIGUOUS_BUDGET_REVISION_RE.search(text))

    def extract_allergens(self, text: str) -> tuple[list[str], list[str]]:
        """Extract and partition user-stated allergens into `(supported, unsupported)`."""
        raw_candidates: list[str] = []
        for pattern in _ALLERGY_PHRASE_PATTERNS:
            for match in pattern.finditer(text):
                segment = match.group(1).strip()
                if not segment:
                    continue
                parts = re.split(r"(?i)\s*(?:,|&|/|\band\b|\bor\b)\s*", segment)
                for part in parts:
                    cleaned = part.strip(" .,!?;:\"'()")
                    if not cleaned:
                        continue
                    try:
                        tag = normalize_allergen_tag(cleaned)
                    except ValueError:
                        continue
                    if tag in _ALLERGEN_STOP_WORDS:
                        continue
                    tag = _ALLERGEN_SYNONYMS.get(tag, tag)
                    raw_candidates.append(tag)

        if not raw_candidates:
            return [], []
        return partition_allergens(raw_candidates)

    def process_user_message(
        self,
        *,
        conversation: Conversation,
        user_message: str,
        llm_fallback_extractor: OptionalLLMExtractor | None = None,
    ) -> ExtractedConstraints:
        """Parse constraints from a user turn, validate, and persist on `conversation`."""
        existing_cap = conversation.active_max_total_inr
        detected_cap, is_explicit_revision = self.extract_spending_cap(user_message)
        ambiguous_revision = self.is_ambiguous_budget_revision(
            user_message,
            detected_cap,
        )

        # Hybrid fallback: ONLY invoked if deterministic parser found neither an
        # unambiguous cap nor an ambiguous revision. Deterministic parser ALWAYS wins.
        if (
            detected_cap is None
            and not ambiguous_revision
            and llm_fallback_extractor is not None
        ):
            candidate = llm_fallback_extractor(user_message, existing_cap)
            if isinstance(candidate, int) and 1 <= candidate <= _MAX_ALLOWED_CAP_INR:
                # Backend validation: never accept a cap increase unless that exact
                # positive integer appears in the user's message.
                digits_in_msg = {
                    int(m.replace(",", ""))
                    for m in re.findall(r"\b\d{1,3}(?:,\d{3})+|\b\d{2,7}\b", user_message)
                }
                if candidate in digits_in_msg:
                    if existing_cap is None or candidate <= existing_cap:
                        detected_cap = candidate
                    elif _EXPLICIT_REVISION_RE.search(user_message):
                        detected_cap = candidate
                        is_explicit_revision = True

        clarification_required = False
        clarification_message: str | None = None

        if ambiguous_revision and existing_cap is not None:
            # Never silently clear or raise an active request spending cap.
            clarification_required = True
            clarification_message = (
                f"Your current request spending limit is ₹{existing_cap}. "
                "Please specify the exact new maximum total in INR "
                "(for example, 'make my limit ₹500') before I change or lift it."
            )
        elif detected_cap is not None:
            if existing_cap is None:
                conversation.active_max_total_inr = detected_cap
            elif detected_cap <= existing_cap:
                conversation.active_max_total_inr = detected_cap
            elif is_explicit_revision:
                conversation.active_max_total_inr = detected_cap
            else:
                # Non-revision higher figure cannot silently raise an existing cap.
                clarification_required = True
                clarification_message = (
                    f"Your current request spending limit is ₹{existing_cap}. "
                    f"If you want to raise it to ₹{detected_cap}, please confirm explicitly "
                    f"(for example, 'change my limit to ₹{detected_cap}')."
                )

        supported_allergens, unsupported_allergens = self.extract_allergens(user_message)
        merged_unsupported = sorted(
            set(conversation.active_unsupported_allergens or [])
            | set(unsupported_allergens)
        )
        if merged_unsupported != list(conversation.active_unsupported_allergens or []):
            conversation.active_unsupported_allergens = merged_unsupported

        return ExtractedConstraints(
            detected_max_total_inr=detected_cap,
            is_explicit_revision=is_explicit_revision,
            ambiguous_budget_revision=ambiguous_revision,
            detected_supported_allergens=tuple(supported_allergens),
            detected_unsupported_allergens=tuple(unsupported_allergens),
            active_max_total_inr=conversation.active_max_total_inr,
            active_unsupported_allergens=tuple(
                conversation.active_unsupported_allergens or []
            ),
            clarification_required=clarification_required,
            clarification_message=clarification_message,
        )

    def effective_unsupported_allergens(
        self,
        *,
        user: User,
        conversation: Conversation,
    ) -> list[str]:
        """Union of persistent profile unsupported allergens and conversation-active ones."""
        return sorted(
            set(user.unsupported_allergens or [])
            | set(conversation.active_unsupported_allergens or [])
        )

    def apply_tool_constraints(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        user: User,
        conversation: Conversation,
    ) -> ToolConstraintOutcome:
        """Authoritatively inject active `max_total_inr` and fail-closed unsupported allergens."""
        args = dict(arguments)
        unsupported = self.effective_unsupported_allergens(
            user=user,
            conversation=conversation,
        )

        # Fail-closed enforcement for unsupported allergens on any cart/order mutation.
        if tool_name in {"add_to_cart", "preview_order", "place_order"} and unsupported:
            supported_list = ", ".join(SUPPORTED_ALLERGENS)
            return ToolConstraintOutcome(
                allowed=False,
                arguments=args,
                block_code="ALLERGEN_UNVERIFIABLE",
                block_message=(
                    f"Cannot verify safety for unsupported allergen(s) {unsupported}. "
                    f"The catalog only tracks the 7 canonical allergen tags ({supported_list}) "
                    "and has no ingredients list, so this item cannot be added or ordered safely."
                ),
                block_details={
                    "unsupported_allergens": unsupported,
                    "supported_allergens": list(SUPPORTED_ALLERGENS),
                },
            )

        # Authoritatively carry active_max_total_inr into add_to_cart and preview_order.
        # The LLM can never drop or loosen the persisted spending cap.
        active_cap = conversation.active_max_total_inr
        if tool_name in {"add_to_cart", "preview_order"} and active_cap is not None:
            llm_cap = args.get("max_total_inr")
            if isinstance(llm_cap, int) and not isinstance(llm_cap, bool) and llm_cap > 0:
                args["max_total_inr"] = min(llm_cap, active_cap)
            else:
                args["max_total_inr"] = active_cap

        return ToolConstraintOutcome(allowed=True, arguments=args)

    def build_unsupported_allergen_notice(
        self,
        *,
        user: User,
        conversation: Conversation,
    ) -> str | None:
        """Return a security boundary reminder if unsupported allergens are active."""
        unsupported = self.effective_unsupported_allergens(
            user=user,
            conversation=conversation,
        )
        if not unsupported:
            return None
        return (
            f"FAIL-CLOSED ALLERGEN NOTICE: User has unsupported allergen restriction(s): {unsupported}. "
            "Because the dataset only tracks 7 canonical allergens and has NO ingredients list, "
            "an empty dish allergen array does NOT prove safety. NEVER claim any dish is safe for these allergens."
        )
