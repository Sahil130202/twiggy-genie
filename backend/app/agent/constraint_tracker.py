"""ConstraintTracker: PostgreSQL-persisted request spending caps & unsupported allergens.

The LLM context window is NEVER authoritative for spending caps or allergy
restrictions. This module deterministically parses unambiguous INR budget caps,
explicit cap revisions, ambiguous revision attempts, and unsupported allergen
disclosures, persists them on `conversations`, and injects/enforces them before
every commerce tool call.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Literal
import uuid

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

# Affirmative dish/ingredient synonyms per canonical allergen for conflict detection.
# Evaluated per occurrence against local negation and allergy-declaration clauses.
_ALLERGEN_REQUEST_TERMS: dict[str, tuple[str, ...]] = {
    "egg": (
        "egg",
        "eggs",
        "omelette",
        "omelet",
        "bhurji",
        "anda",
        "shakshuka",
        "frittata",
    ),
    "dairy": (
        "dairy",
        "milk",
        "cheese",
        "paneer",
        "butter",
        "ghee",
        "cream",
        "malai",
        "curd",
        "yogurt",
        "yoghurt",
        "lassi",
        "kheer",
        "kulfi",
        "rasmalai",
        "rabri",
        "khoya",
        "mawa",
        "cheddar",
        "mozzarella",
        "parmesan",
        "ricotta",
        "ice cream",
        "milkshake",
        "dahi",
        "raita",
    ),
    "peanut": (
        "peanut",
        "peanuts",
        "groundnut",
        "groundnuts",
        "moongphali",
        "mungfali",
        "singdana",
        "satay",
    ),
    "tree_nut": (
        "tree nut",
        "tree nuts",
        "almond",
        "almonds",
        "badam",
        "cashew",
        "cashews",
        "kaju",
        "walnut",
        "walnuts",
        "pistachio",
        "pistachios",
        "pista",
        "hazelnut",
        "hazelnuts",
        "pecan",
        "pecans",
        "macadamia",
        "pine nut",
        "pine nuts",
        "nutella",
    ),
    "gluten": (
        "gluten",
        "wheat",
        "maida",
        "roti",
        "chapati",
        "chapatti",
        "phulka",
        "naan",
        "paratha",
        "parotta",
        "kulcha",
        "bhatura",
        "bhature",
        "puri",
        "poori",
        "pasta",
        "noodle",
        "noodles",
        "macaroni",
        "spaghetti",
        "lasagna",
        "pizza",
        "burger",
        "sandwich",
        "bread",
        "toast",
        "croissant",
        "waffle",
        "pancake",
        "brownie",
        "cake",
        "pastry",
        "samosa",
        "kachori",
        "momo",
        "momos",
        "dumpling",
        "dumplings",
        "ramen",
        "udon",
        "chowmein",
        "hakka",
        "wrap",
        "wraps",
        "frankie",
        "roll",
        "rolls",
    ),
    "soy": (
        "soy",
        "soya",
        "soybean",
        "soybeans",
        "tofu",
        "edamame",
        "teriyaki",
        "miso",
        "tempeh",
        "soy sauce",
        "soya chunks",
        "soya chaap",
    ),
    "shellfish": (
        "shellfish",
        "prawn",
        "prawns",
        "shrimp",
        "shrimps",
        "crab",
        "crabs",
        "lobster",
        "lobsters",
        "oyster",
        "oysters",
        "mussel",
        "mussels",
        "clam",
        "clams",
        "scallop",
        "scallops",
        "squid",
        "calamari",
        "jhinga",
        "chingri",
    ),
}

_ALLERGEN_REQUEST_REGEXES: dict[str, re.Pattern[str]] = {
    allergen: re.compile(
        r"(?i)\b(?:"
        + "|".join(
            re.escape(term)
            for term in sorted(terms, key=len, reverse=True)
        )
        + r")\b"
    )
    for allergen, terms in _ALLERGEN_REQUEST_TERMS.items()
}

# Plant-based dairy homonyms that should not falsely trigger a dairy conflict.
_PLANT_DAIRY_PREFIX_RE = re.compile(
    r"(?i)\b(?:coconut|almond|oat|soy|soya|rice|cashew|peanut|nut|cocoa|shea)\s+$"
)

# Clause pivots that start a new affirmative request after an earlier negation/declaration.
# Negative lookbehinds ensure negated verbs ("don't want", "do not give me") are NOT split.
_CLAUSE_PIVOT_RE = re.compile(
    r"(?i)(?<!n't\s)(?<!not\s)(?<!dont\s)(?<!never\s)\b(?:"
    r"but|however|though|although|instead|yet|"
    r"can\s+i\s+(?:get|have|order)|could\s+i\s+(?:get|have|order)|"
    r"may\s+i\s+(?:get|have|order)|"
    r"(?:get|give|bring|send|order|find|make|show)\s+me|"
    r"(?:i\s+)?(?:want|need|craving|would\s+like|'d\s+like)|"
    r"please\s+(?:get|give|order|add|bring|make)|"
    r"let'?s\s+(?:get|have|order)"
    r")\b"
)

_TRAILING_NEGATION_OR_DECL_RE = re.compile(
    r"(?i)^(?:[\s\-]*free\b|less\b|\s+(?:free|allerg(?:y|ies|ic)|intoleran(?:ce|t))\b)"
)

_FREE_MODIFIER_PREFIX_RE = re.compile(
    r"(?i)\b(?:gluten|dairy|milk|lactose|egg|peanut|nut|tree[\s\-]?nut|soy|soya|shellfish)[\s\-]*(?:free|less)\s+$"
)

_ALLERGY_DECL_HEAD = (
    r"(?:"
    r"(?:severely\s+|highly\s+)?allergic\s+to|"
    r"allerg(?:y|ies)\s+to|"
    r"intolerant\s+to|"
    r"intolerance\s+to|"
    r"(?:can'?t|cannot|cant)\s+(?:eat|have|tolerate)"
    r")"
)

_NEGATION_HEAD = (
    r"(?:"
    r"no|not|never|zero|without|w/o|minus|except|avoid(?:ing)?|skip(?:ping)?|"
    r"exclude(?:d|ing)?|free\s+of|hold(?:\s+the)?|"
    r"(?:don'?t|do\s+not|dont)\s+(?:want|like|eat|add|include|put|have|give\s+me|bring\s+me|send\s+me|order\s+me)"
    r")"
)

_COMBINED_NEG_OR_DECL_HEAD = rf"(?:{_ALLERGY_DECL_HEAD}|{_NEGATION_HEAD})"

# Direct negation/declaration scope across `and`/`or`/`&`/`/` without crossing commas.
_PRECEDING_DIRECT_NEG_RE = re.compile(
    rf"(?i)\b{_COMBINED_NEG_OR_DECL_HEAD}\s+"
    r"(?:(?:any|the|a|an|extra|added)\s+)?"
    r"(?:[a-z0-9\-]+(?:\s+[a-z0-9\-]+)?\s+(?:and|or|&|/)\s+)*$"
)

# Comma-list allergy declaration scope (e.g., "allergic to peanuts, soy, dairy").
_PRECEDING_DECL_COMMA_LIST_RE = re.compile(
    rf"(?i)\b{_ALLERGY_DECL_HEAD}\s+"
    r"(?:(?:any|the|a|an)\s+)?"
    r"(?:[a-z0-9\-]+(?:\s+[a-z0-9\-]+)?\s*,\s*)+(?:(?:and|or)\s+)?$"
)

# Comma-list negation scope (e.g., "without milk, butter, or cheese").
_PRECEDING_NEG_COMMA_LIST_RE = re.compile(
    rf"(?i)\b{_NEGATION_HEAD}\s+"
    r"(?:(?:any|the|a|an)\s+)?"
    r"(?:[a-z0-9\-]+(?:\s+[a-z0-9\-]+)?\s*,\s*)+(?P<conj>(?:and|or)\s+)?$"
)

_AFTER_LIST_CONTINUATION_RE = re.compile(r"(?i)^\s*,\s*(?:and|or)\b")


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


_ALLERGY_HYPOTHETICAL_PREFIX_RE = re.compile(
    r"(?i)\b(?:what\s+if|hypothetically|suppose|imagine|pretend|for\s+example|e\.g\.)\b[^.!?;]{0,40}$"
)

_ALLERGEN_CONSENT_ORDER_WORDS_RE = re.compile(
    r"(?i)\b(?:place\s+(?:the\s+|my\s+)?order|confirm\s+(?:the\s+|my\s+)?order|"
    r"order\s+it|book\s+it|high[\s\-]*value|budget\s+override|checkout|preview)\b"
)

_ALLERGEN_CONSENT_EXPLICIT_ACCEPT_RE = re.compile(
    r"(?i)\b(?:"
    r"(?:yes\s*,?\s*)?(?:please\s+)?(?:save|add|store|keep|persist|update|remember)\s+"
    r"(?:it|them|this|that|[a-z0-9_\-\s]{1,40})\s+"
    r"(?:to\s+(?:my\s+)?profile|in\s+(?:my\s+)?profile|permanently)|"
    r"(?:yes\s*,?\s*)?(?:please\s+)?(?:save|persist)\s+(?:to\s+(?:my\s+)?profile|permanently)|"
    r"(?:yes\s*,?\s*)?i\s+(?:consent|agree|confirm)\s+(?:to\s+)?(?:saving|adding|persisting)"
    r")\b"
)

_ALLERGEN_CONSENT_SIMPLE_ACCEPT_RE = re.compile(
    r"(?i)^\s*(?:yes(?:\s*,?\s*(?:please|do\s+it|go\s+ahead|save\s+(?:it|them)|sure|okay|ok))?|"
    r"please\s+save(?:\s+(?:it|them))?|save\s+(?:it|them)|sure|yep|yeah)\s*[.!]?\s*$"
)

_ALLERGEN_CONSENT_DECLINE_RE = re.compile(
    r"(?i)\b(?:"
    r"don'?t\s+(?:save|add|persist|store|update)|"
    r"do\s+not\s+(?:save|add|persist|store|update)|"
    r"not\s+(?:now|permanently|to\s+(?:my\s+)?profile)|"
    r"(?:only|just)\s+(?:for\s+)?this\s+(?:chat|conversation|order|session)|"
    r"this\s+(?:chat|conversation)\s+only|"
    r"keep\s+(?:it\s+|them\s+)?(?:for\s+)?this\s+(?:chat|conversation)\s+only|"
    r"decline|skip\s+(?:saving|updating)|no\s+thanks?"
    r")\b|^\s*no\s*[.!]?\s*$"
)

_ALLERGEN_CONSENT_AMBIGUOUS_RE = re.compile(
    r"(?i)(?:\?|\b(?:maybe|not\s+sure|unsure|wait|hold\s+on|depends|what\s+does|"
    r"but|however|instead|later|think\s+about|perhaps|might)\b)"
)


@dataclass(frozen=True, slots=True)
class AllergenConsentEvaluation:
    """Result of evaluating a subsequent user turn against a pending allergy-save consent."""

    decision: Literal["none", "accept", "decline", "ambiguous"]
    allergens: tuple[str, ...] = ()
    response_message: str | None = None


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
                prefix = text[max(0, match.start() - 50) : match.start()]
                if _ALLERGY_HYPOTHETICAL_PREFIX_RE.search(prefix):
                    continue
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

    def record_pending_allergen_consent(
        self,
        *,
        conversation: Conversation,
        user: User,
        turn_id: uuid.UUID,
        detected_unsupported: Sequence[str],
    ) -> tuple[str, ...]:
        """Record newly disclosed unsupported allergens for explicit consent without mutating profile.

        Binds pending consent strictly to `(conversation.id, pending_allergens, prompted_turn_id)`
        inside `conversations.confirmation_gate_state["allergen_consent"]`, separate from
        order confirmation state (F-11).
        """
        existing_profile = set(user.unsupported_allergens or [])
        newly_disclosed = sorted(
            {tag for tag in detected_unsupported if tag and tag not in existing_profile}
        )
        if not newly_disclosed:
            return ()

        state = (
            dict(conversation.confirmation_gate_state)
            if isinstance(conversation.confirmation_gate_state, dict)
            else {}
        )
        prior_consent = (
            dict(state.get("allergen_consent"))
            if isinstance(state.get("allergen_consent"), dict)
            else {}
        )
        prior_pending = (
            list(prior_consent.get("pending_allergens") or [])
            if prior_consent.get("status") == "PENDING_CONSENT"
            else []
        )
        merged_pending = sorted(
            {tag for tag in [*prior_pending, *newly_disclosed] if tag not in existing_profile}
        )
        if not merged_pending:
            return ()

        state["allergen_consent"] = {
            "status": "PENDING_CONSENT",
            "pending_allergens": merged_pending,
            "prompted_turn_id": str(turn_id),
            "conversation_id": str(conversation.id),
            "resolved_at": None,
        }
        conversation.confirmation_gate_state = state
        return tuple(merged_pending)

    def get_pending_allergen_consent(
        self,
        conversation: Conversation,
    ) -> dict[str, Any] | None:
        """Return active pending allergen consent record if bound to this conversation."""
        state = (
            conversation.confirmation_gate_state
            if isinstance(conversation.confirmation_gate_state, dict)
            else {}
        )
        consent = state.get("allergen_consent")
        if not isinstance(consent, dict):
            return None
        if consent.get("status") != "PENDING_CONSENT":
            return None
        if str(consent.get("conversation_id") or "") != str(conversation.id):
            return None
        pending = [str(a) for a in (consent.get("pending_allergens") or []) if str(a).strip()]
        if not pending:
            return None
        return consent

    def resolve_allergen_consent_state(
        self,
        *,
        conversation: Conversation,
        decision: Literal["ACCEPTED", "DECLINED"],
    ) -> None:
        """Persist explicit consent resolution while preserving conversation fail-closed state."""
        state = (
            dict(conversation.confirmation_gate_state)
            if isinstance(conversation.confirmation_gate_state, dict)
            else {}
        )
        prior = (
            dict(state.get("allergen_consent"))
            if isinstance(state.get("allergen_consent"), dict)
            else {}
        )
        prior["status"] = decision
        prior["resolved_allergens"] = list(prior.get("pending_allergens") or [])
        prior["pending_allergens"] = []
        prior["conversation_id"] = str(conversation.id)
        prior["resolved_at"] = datetime.now(timezone.utc).isoformat()
        state["allergen_consent"] = prior
        conversation.confirmation_gate_state = state

    def evaluate_allergen_consent_turn(
        self,
        *,
        conversation: Conversation,
        current_turn_id: uuid.UUID,
        user_message: str,
        order_confirmation_active: bool,
    ) -> AllergenConsentEvaluation:
        """Evaluate whether a subsequent turn explicitly accepts, declines, or is ambiguous on saving allergens."""
        consent = self.get_pending_allergen_consent(conversation)
        if consent is None:
            return AllergenConsentEvaluation(decision="none")

        # Never accept same-turn consent; require an explicit subsequent user turn.
        if str(consent.get("prompted_turn_id") or "") == str(current_turn_id):
            return AllergenConsentEvaluation(decision="none")

        pending = tuple(str(a) for a in (consent.get("pending_allergens") or []))
        allergens_label = ", ".join(pending)
        cleaned = user_message.strip()
        if not cleaned:
            return AllergenConsentEvaluation(decision="none")

        # Strictly separate order confirmation from allergy persistence consent.
        if _ALLERGEN_CONSENT_ORDER_WORDS_RE.search(cleaned):
            return AllergenConsentEvaluation(decision="none")

        # Explicit decline takes precedence over accidental matches.
        if _ALLERGEN_CONSENT_DECLINE_RE.search(cleaned):
            return AllergenConsentEvaluation(
                decision="decline",
                allergens=pending,
                response_message=(
                    f"Understood — I have NOT saved {allergens_label} to your permanent profile. "
                    f"I will keep {allergens_label} strictly fail-closed for the rest of this conversation, "
                    "but new conversations will only inherit restrictions saved in your Profile."
                ),
            )

        # Ambiguous/hedging replies NEVER mutate the permanent profile.
        if _ALLERGEN_CONSENT_AMBIGUOUS_RE.search(cleaned):
            return AllergenConsentEvaluation(
                decision="ambiguous",
                allergens=pending,
                response_message=(
                    f"I have not updated your permanent profile yet because your reply was unclear. "
                    f"Your {allergens_label} restriction remains active in this conversation. "
                    f"Please reply clearly with 'Yes, save {allergens_label} to my profile' to persist it across future conversations, "
                    "or 'No, keep for this chat only' to keep it limited to this conversation."
                ),
            )

        # Explicit profile-save wording works unambiguously even if an order preview existed.
        if _ALLERGEN_CONSENT_EXPLICIT_ACCEPT_RE.search(cleaned):
            return AllergenConsentEvaluation(
                decision="accept",
                allergens=pending,
                response_message=(
                    f"Saved {allergens_label} to your permanent allergy profile. "
                    "It will now be enforced fail-closed across all future conversations, cart actions, and orders "
                    "(any prior pending order preview has been invalidated)."
                ),
            )

        # Short unambiguous affirmative ("yes" / "yes please" / "sure") is accepted ONLY
        # when no order confirmation is simultaneously pending.
        if not order_confirmation_active and _ALLERGEN_CONSENT_SIMPLE_ACCEPT_RE.match(cleaned):
            return AllergenConsentEvaluation(
                decision="accept",
                allergens=pending,
                response_message=(
                    f"Saved {allergens_label} to your permanent allergy profile. "
                    "It will now be enforced fail-closed across all future conversations, cart actions, and orders "
                    "(any prior pending order preview has been invalidated)."
                ),
            )

        return AllergenConsentEvaluation(decision="none")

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

        # Authoritatively carry active_max_total_inr into cart/order mutations AND
        # catalog lookups. Because every order requires quantity >= 1 with ₹0 fee/tax,
        # no individual dish priced above active_max_total_inr can ever be compliant.
        active_cap = conversation.active_max_total_inr
        if active_cap is not None:
            if tool_name in {"add_to_cart", "preview_order"}:
                llm_cap = args.get("max_total_inr")
                if isinstance(llm_cap, int) and not isinstance(llm_cap, bool) and llm_cap > 0:
                    args["max_total_inr"] = min(llm_cap, active_cap)
                else:
                    args["max_total_inr"] = active_cap
            elif tool_name in {"search_restaurants", "get_menu"}:
                llm_dish_cap = args.get("max_dish_price")
                if (
                    isinstance(llm_dish_cap, int)
                    and not isinstance(llm_dish_cap, bool)
                    and llm_dish_cap > 0
                ):
                    args["max_dish_price"] = min(llm_dish_cap, active_cap)
                else:
                    args["max_dish_price"] = active_cap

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

    def detect_requested_allergen_conflicts(
        self,
        user_message: str,
        user_allergens: Sequence[str],
    ) -> tuple[str, ...]:
        """Detect canonical allergens from `user_allergens` affirmatively requested in `user_message`.

        Evaluates every synonym occurrence individually against local negation,
        trailing `-free`/`allergy` suffixes, and allergy declarations so phrases like
        "no peanuts", "without dairy", "jain food, gluten free", and
        "chinese food, I am allergic to soy" return `()`, while affirmative requests
        like "egg fried rice please", "I am allergic to egg, can I get egg fried rice?",
        and "no paneer, get me cheese dosa" flag the conflicting canonical allergen(s).
        """
        if not user_message or not user_allergens:
            return ()

        active_canonical = sorted(
            {
                str(tag).strip().lower()
                for tag in user_allergens
                if str(tag).strip().lower() in SUPPORTED_ALLERGENS
            }
        )
        if not active_canonical:
            return ()

        conflicts: list[str] = []
        for allergen in active_canonical:
            pattern = _ALLERGEN_REQUEST_REGEXES.get(allergen)
            if pattern is None:
                continue

            for match in pattern.finditer(user_message):
                term_lower = match.group(0).lower()
                before_raw = user_message[: match.start()]
                after_raw = user_message[match.end() :]

                # Ignore plant-based milk/butter/cream homonyms for dairy conflict checks.
                if allergen == "dairy" and term_lower in {"milk", "butter", "cream"}:
                    if _PLANT_DAIRY_PREFIX_RE.search(before_raw):
                        continue

                # 1. Trailing negation or allergy declaration ("gluten free", "egg-free", "peanut allergy").
                if _TRAILING_NEGATION_OR_DECL_RE.match(after_raw):
                    continue

                # 2. Isolate the local clause preceding this occurrence:
                #    split at strong sentence boundaries and affirmative request pivots.
                before_sentence = re.split(r"[.!?;:\n]", before_raw)[-1]
                pivots = list(_CLAUSE_PIVOT_RE.finditer(before_sentence))
                before_clause = (
                    before_sentence[pivots[-1].end() :] if pivots else before_sentence
                )

                # 3. Free-modifier immediately before dish ("gluten-free pasta", "dairy-free ice cream").
                if _FREE_MODIFIER_PREFIX_RE.search(before_clause):
                    continue

                # 4. Direct preceding negation or allergy declaration without crossing commas
                #    ("no peanuts", "without dairy", "allergic to soy", "don't want egg or milk").
                if _PRECEDING_DIRECT_NEG_RE.search(before_clause):
                    continue

                # 5. Comma-separated allergy declaration list ("allergic to peanuts, soy, dairy").
                if _PRECEDING_DECL_COMMA_LIST_RE.search(before_clause):
                    continue

                # 6. Comma-separated negation list ("without milk, butter, or cheese"):
                #    only treat a post-comma term as negated if joined with `and`/`or`
                #    or immediately followed by `, and` / `, or`.
                neg_list_match = _PRECEDING_NEG_COMMA_LIST_RE.search(before_clause)
                if neg_list_match is not None and (
                    neg_list_match.group("conj")
                    or _AFTER_LIST_CONTINUATION_RE.match(after_raw)
                ):
                    continue

                # Affirmative conflict detected for this canonical allergen.
                conflicts.append(allergen)
                break

        return tuple(conflicts)
