"""Deterministic, fail-closed dietary and allergen safety guardrail service.

This service is the single authoritative choke point for evaluating dish safety
against an authenticated user's profile. It never depends on an LLM, prompt,
frontend flag, or client-supplied safety assertion, and never mutates input
user or dish records.

Phase 3A exposes read-only assessments for catalog search and menus; Phase 3B/3C
reuse the exact same methods at cart, preview, and order-placement boundaries.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from fastapi import status

from app.core.constants import SUPPORTED_ALLERGENS_SET, SUPPORTED_DIETS_SET
from app.core.errors import AppError
from app.models.catalog import DISH_VEG_TYPES, Dish
from app.models.user import User

AllergenStatus = Literal["safe", "blocked", "unverifiable"]

REASON_ALLERGEN_BLOCKED = "ALLERGEN_BLOCKED"
REASON_ALLERGEN_UNVERIFIABLE = "ALLERGEN_UNVERIFIABLE"
REASON_DIET_BLOCKED = "DIET_BLOCKED"
REASON_JAIN_COMPATIBILITY_UNCERTAIN = "JAIN_COMPATIBILITY_UNCERTAIN"

# Total strictness ordering of supported user diets:
# jain ⊂ veg ⊂ eggetarian ⊂ nonveg.
_DIET_STRICTNESS_RANK: dict[str, int] = {
    "nonveg": 0,
    "eggetarian": 1,
    "veg": 2,
    "jain": 3,
}
_DISH_VEG_TYPES_SET: frozenset[str] = frozenset(DISH_VEG_TYPES)


@dataclass(frozen=True, slots=True)
class DishSafetyAssessment:
    """Immutable structured result of evaluating one dish for a user profile.

    Semantics:
    - `safe_for_user`: True iff `diet_compatible` is True AND `allergen_status == "safe"`.
    - `diet_compatible`: True iff the dish satisfies the effective dietary policy
      (`veg`, `jain`, `eggetarian`, `nonveg`), failing closed on `jain_friendly=None`.
    - `allergen_status`:
        * `"blocked"`: One or more canonical user allergens match the dish's
          explicit or implicit (`veg_type == "egg"` -> `"egg"`) allergen tags.
        * `"unverifiable"`: No canonical allergen matched, AND either
          `dish.allergens IS NULL` or the user has unsupported allergen tags
          outside the 7 canonical dataset tags. Never claims safety.
        * `"safe"`: `dish.allergens` is a non-null list, user has no unsupported
          allergens, and the intersection with user's canonical allergens is empty.
    - `matched_allergens`: Sorted canonical allergens matched on this dish.
    - `unsupported_allergens`: Sorted unrecognized user allergens that prevent
      safety verification.
    - `reason_code`: Primary deterministic block code (`ALLERGEN_BLOCKED` >
      `DIET_BLOCKED` / `JAIN_COMPATIBILITY_UNCERTAIN` > `ALLERGEN_UNVERIFIABLE`),
      or `None` when `safe_for_user` is True.
    """

    dish_id: str
    safe_for_user: bool
    diet_compatible: bool
    allergen_status: AllergenStatus
    matched_allergens: tuple[str, ...]
    unsupported_allergens: tuple[str, ...]
    reason_code: str | None


class SafetyGuardrailService:
    """Stateless deterministic safety engine for dietary and allergen enforcement."""

    @staticmethod
    def resolve_effective_diet(user_diet: str, requested_diet: str | None) -> str:
        """Return the stricter of the user's profile diet and an optional search filter.

        A request filter may tighten restrictions (e.g., `veg` user filtering for
        `jain`, or `nonveg` user filtering for `veg`), but can NEVER loosen the
        authenticated user's actual dietary restriction.
        """
        if user_diet not in SUPPORTED_DIETS_SET:
            raise ValueError(f"Unsupported user diet: {user_diet!r}")
        if requested_diet is None:
            return user_diet
        if requested_diet not in SUPPORTED_DIETS_SET:
            raise ValueError(f"Unsupported requested diet: {requested_diet!r}")

        if _DIET_STRICTNESS_RANK[requested_diet] > _DIET_STRICTNESS_RANK[user_diet]:
            return requested_diet
        return user_diet

    @staticmethod
    def evaluate_diet(
        user_diet: str,
        dish_veg_type: str,
        dish_jain_friendly: bool | None,
    ) -> tuple[bool, str | None]:
        """Evaluate dietary compatibility strictly without prompt/note overrides.

        Matrix:
        - `veg`: only `dish.veg_type == "veg"`
        - `eggetarian`: `dish.veg_type in ("veg", "egg")`
        - `jain`: `dish.veg_type == "veg"` AND `dish.jain_friendly is True`
          (`False` -> `DIET_BLOCKED`, `None` -> `JAIN_COMPATIBILITY_UNCERTAIN`)
        - `nonveg`: permits `veg`, `egg`, `nonveg`
        """
        if user_diet not in SUPPORTED_DIETS_SET or dish_veg_type not in _DISH_VEG_TYPES_SET:
            return False, REASON_DIET_BLOCKED

        if user_diet == "nonveg":
            return True, None

        if user_diet == "eggetarian":
            if dish_veg_type in ("veg", "egg"):
                return True, None
            return False, REASON_DIET_BLOCKED

        if user_diet == "veg":
            if dish_veg_type == "veg":
                return True, None
            return False, REASON_DIET_BLOCKED

        # user_diet == "jain"
        if dish_veg_type != "veg":
            return False, REASON_DIET_BLOCKED
        if dish_jain_friendly is True:
            return True, None
        if dish_jain_friendly is None:
            return False, REASON_JAIN_COMPATIBILITY_UNCERTAIN
        return False, REASON_DIET_BLOCKED

    @classmethod
    def evaluate_dish(
        cls,
        *,
        user_diet: str,
        user_allergens: Sequence[str],
        user_unsupported_allergens: Sequence[str],
        dish_id: str,
        dish_veg_type: str,
        dish_jain_friendly: bool | None,
        dish_allergens: Sequence[str] | None,
        extra_unsupported_allergens: Sequence[str] = (),
    ) -> DishSafetyAssessment:
        """Pure, non-mutating safety assessment for one dish against user attributes."""
        diet_compatible, diet_reason = cls.evaluate_diet(
            user_diet=user_diet,
            dish_veg_type=dish_veg_type,
            dish_jain_friendly=dish_jain_friendly,
        )

        # Partition defensively in case an unrecognized tag is passed directly.
        user_canonical: set[str] = set()
        user_unsupported: set[str] = set()
        for raw in user_allergens:
            tag = raw.strip().lower()
            if not tag:
                continue
            if tag in SUPPORTED_ALLERGENS_SET:
                user_canonical.add(tag)
            else:
                user_unsupported.add(tag)

        for raw in (*user_unsupported_allergens, *extra_unsupported_allergens):
            tag = raw.strip().lower()
            if tag:
                user_unsupported.add(tag)

        # Implicit allergens: dish.veg_type == "egg" always implies canonical "egg".
        implicit_allergens: set[str] = {"egg"} if dish_veg_type == "egg" else set()
        if dish_allergens is None:
            known_dish_allergens = implicit_allergens
        else:
            known_dish_allergens = (
                {a.strip().lower() for a in dish_allergens if a.strip()}
                | implicit_allergens
            )

        matched_allergens = tuple(sorted(known_dish_allergens & user_canonical))
        sorted_unsupported = tuple(sorted(user_unsupported))

        allergen_status: AllergenStatus
        allergen_reason: str | None
        if matched_allergens:
            allergen_status = "blocked"
            allergen_reason = REASON_ALLERGEN_BLOCKED
        elif dish_allergens is None or sorted_unsupported:
            # Fail closed: distinguish NULL from [], and never certify dishes
            # against untracked allergens outside the 7 canonical tags.
            allergen_status = "unverifiable"
            allergen_reason = REASON_ALLERGEN_UNVERIFIABLE
        else:
            allergen_status = "safe"
            allergen_reason = None

        safe_for_user = diet_compatible and allergen_status == "safe"

        # Deterministic primary reason priority:
        # 1. Known canonical allergen match (life-safety)
        # 2. Dietary incompatibility / Jain uncertainty
        # 3. Unverifiable allergen safety (NULL metadata or unsupported user allergens)
        reason_code: str | None
        if allergen_reason == REASON_ALLERGEN_BLOCKED:
            reason_code = REASON_ALLERGEN_BLOCKED
        elif not diet_compatible:
            reason_code = diet_reason
        elif allergen_reason == REASON_ALLERGEN_UNVERIFIABLE:
            reason_code = REASON_ALLERGEN_UNVERIFIABLE
        else:
            reason_code = None

        return DishSafetyAssessment(
            dish_id=dish_id,
            safe_for_user=safe_for_user,
            diet_compatible=diet_compatible,
            allergen_status=allergen_status,
            matched_allergens=matched_allergens,
            unsupported_allergens=sorted_unsupported,
            reason_code=reason_code,
        )

    @classmethod
    def assess_dish_for_user(
        cls,
        user: User,
        dish: Dish,
        *,
        effective_diet: str | None = None,
        extra_unsupported_allergens: Sequence[str] = (),
    ) -> DishSafetyAssessment:
        """Evaluate an ORM Dish against a live authenticated ORM User without mutating either."""
        diet_to_enforce = (
            cls.resolve_effective_diet(user.diet, effective_diet)
            if effective_diet is not None
            else user.diet
        )
        return cls.evaluate_dish(
            user_diet=diet_to_enforce,
            user_allergens=user.allergens,
            user_unsupported_allergens=user.unsupported_allergens,
            dish_id=dish.id,
            dish_veg_type=dish.veg_type,
            dish_jain_friendly=dish.jain_friendly,
            dish_allergens=dish.allergens,
            extra_unsupported_allergens=extra_unsupported_allergens,
        )

    @classmethod
    def assert_dish_safe_for_user(
        cls,
        user: User,
        dish: Dish,
        *,
        extra_unsupported_allergens: Sequence[str] = (),
    ) -> DishSafetyAssessment:
        """Enforce dish safety and raise a structured 422 AppError if blocked/unverifiable.

        Intended for cart, order preview, and order placement choke points in Phase 3B/3C.
        """
        assessment = cls.assess_dish_for_user(
            user,
            dish,
            extra_unsupported_allergens=extra_unsupported_allergens,
        )
        if assessment.safe_for_user:
            return assessment

        code = assessment.reason_code or REASON_DIET_BLOCKED
        details: dict[str, object] = {
            "dish_id": assessment.dish_id,
            "diet_compatible": assessment.diet_compatible,
            "allergen_status": assessment.allergen_status,
        }
        if assessment.matched_allergens:
            details["matched_allergens"] = list(assessment.matched_allergens)
        if assessment.unsupported_allergens:
            details["unsupported_allergens"] = list(assessment.unsupported_allergens)

        messages = {
            REASON_ALLERGEN_BLOCKED: (
                f"Dish {dish.id} contains allergens restricted by your profile: "
                f"{', '.join(assessment.matched_allergens)}."
            ),
            REASON_ALLERGEN_UNVERIFIABLE: (
                f"Dish {dish.id} cannot be verified as allergen-safe for your profile."
            ),
            REASON_JAIN_COMPATIBILITY_UNCERTAIN: (
                f"Dish {dish.id} has uncertain Jain compatibility and cannot be ordered."
            ),
            REASON_DIET_BLOCKED: (
                f"Dish {dish.id} is incompatible with your {user.diet} dietary profile."
            ),
        }
        raise AppError(
            code=code,
            message=messages.get(code, f"Dish {dish.id} is not safe for your profile."),
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            details=details,
        )
