"""Unit tests for SafetyGuardrailService (complete diet/allergen matrix & fail-closed rules)."""

import copy
from types import SimpleNamespace

import pytest

from app.core.constants import SUPPORTED_ALLERGENS
from app.core.errors import AppError
from app.services.safety_service import (
    REASON_ALLERGEN_BLOCKED,
    REASON_ALLERGEN_UNVERIFIABLE,
    REASON_DIET_BLOCKED,
    REASON_JAIN_COMPATIBILITY_UNCERTAIN,
    SafetyGuardrailService,
)


# Complete 4 user diets × 3 dish veg_types × 3 jain_friendly states (True, False, None)
@pytest.mark.parametrize(
    ("user_diet", "dish_veg_type", "jain_friendly", "expected_ok", "expected_reason"),
    [
        # veg user
        ("veg", "veg", True, True, None),
        ("veg", "veg", False, True, None),
        ("veg", "veg", None, True, None),
        ("veg", "egg", False, False, REASON_DIET_BLOCKED),
        ("veg", "egg", None, False, REASON_DIET_BLOCKED),
        ("veg", "nonveg", False, False, REASON_DIET_BLOCKED),
        ("veg", "nonveg", None, False, REASON_DIET_BLOCKED),
        # eggetarian user
        ("eggetarian", "veg", True, True, None),
        ("eggetarian", "veg", False, True, None),
        ("eggetarian", "veg", None, True, None),
        ("eggetarian", "egg", False, True, None),
        ("eggetarian", "egg", None, True, None),
        ("eggetarian", "nonveg", False, False, REASON_DIET_BLOCKED),
        ("eggetarian", "nonveg", None, False, REASON_DIET_BLOCKED),
        # jain user (strict fail-closed on jain_friendly=False and jain_friendly=None)
        ("jain", "veg", True, True, None),
        ("jain", "veg", False, False, REASON_DIET_BLOCKED),
        ("jain", "veg", None, False, REASON_JAIN_COMPATIBILITY_UNCERTAIN),
        ("jain", "egg", True, False, REASON_DIET_BLOCKED),
        ("jain", "egg", False, False, REASON_DIET_BLOCKED),
        ("jain", "egg", None, False, REASON_DIET_BLOCKED),
        ("jain", "nonveg", True, False, REASON_DIET_BLOCKED),
        ("jain", "nonveg", False, False, REASON_DIET_BLOCKED),
        ("jain", "nonveg", None, False, REASON_DIET_BLOCKED),
        # nonveg user
        ("nonveg", "veg", True, True, None),
        ("nonveg", "veg", False, True, None),
        ("nonveg", "veg", None, True, None),
        ("nonveg", "egg", False, True, None),
        ("nonveg", "egg", None, True, None),
        ("nonveg", "nonveg", False, True, None),
        ("nonveg", "nonveg", None, True, None),
    ],
)
def test_complete_diet_compatibility_matrix(
    user_diet: str,
    dish_veg_type: str,
    jain_friendly: bool | None,
    expected_ok: bool,
    expected_reason: str | None,
) -> None:
    assessment = SafetyGuardrailService.evaluate_dish(
        user_diet=user_diet,
        user_allergens=[],
        user_unsupported_allergens=[],
        dish_id="D0001",
        dish_veg_type=dish_veg_type,
        dish_jain_friendly=jain_friendly,
        dish_allergens=[],
    )
    assert assessment.diet_compatible is expected_ok
    assert assessment.safe_for_user is expected_ok
    assert assessment.allergen_status == "safe"
    assert assessment.matched_allergens == ()
    assert assessment.reason_code == expected_reason


@pytest.mark.parametrize("allergen", SUPPORTED_ALLERGENS)
def test_all_seven_canonical_allergens_blocked(allergen: str) -> None:
    assessment = SafetyGuardrailService.evaluate_dish(
        user_diet="nonveg",
        user_allergens=[allergen],
        user_unsupported_allergens=[],
        dish_id="D0100",
        dish_veg_type="veg",
        dish_jain_friendly=True,
        dish_allergens=[allergen],
    )
    assert assessment.safe_for_user is False
    assert assessment.diet_compatible is True
    assert assessment.allergen_status == "blocked"
    assert assessment.matched_allergens == (allergen,)
    assert assessment.reason_code == REASON_ALLERGEN_BLOCKED


def test_implicit_egg_allergen_from_dish_veg_type_even_when_allergens_empty_or_null() -> None:
    # Dish has veg_type="egg" with empty explicit allergen array [].
    empty_list_res = SafetyGuardrailService.evaluate_dish(
        user_diet="eggetarian",
        user_allergens=["egg"],
        user_unsupported_allergens=[],
        dish_id="D0200",
        dish_veg_type="egg",
        dish_jain_friendly=False,
        dish_allergens=[],
    )
    assert empty_list_res.safe_for_user is False
    assert empty_list_res.diet_compatible is True
    assert empty_list_res.allergen_status == "blocked"
    assert empty_list_res.matched_allergens == ("egg",)
    assert empty_list_res.reason_code == REASON_ALLERGEN_BLOCKED

    # Dish has veg_type="egg" AND dish_allergens=None: implicit egg match still triggers BLOCKED.
    null_list_res = SafetyGuardrailService.evaluate_dish(
        user_diet="nonveg",
        user_allergens=["egg"],
        user_unsupported_allergens=[],
        dish_id="D0201",
        dish_veg_type="egg",
        dish_jain_friendly=False,
        dish_allergens=None,
    )
    assert null_list_res.safe_for_user is False
    assert null_list_res.allergen_status == "blocked"
    assert null_list_res.matched_allergens == ("egg",)
    assert null_list_res.reason_code == REASON_ALLERGEN_BLOCKED


def test_multiple_canonical_allergen_matches_are_sorted() -> None:
    assessment = SafetyGuardrailService.evaluate_dish(
        user_diet="nonveg",
        user_allergens=["gluten", "dairy", "peanut", "egg"],
        user_unsupported_allergens=[],
        dish_id="D0300",
        dish_veg_type="egg",
        dish_jain_friendly=False,
        dish_allergens=["gluten", "dairy"],  # egg also implied via veg_type="egg"
    )
    assert assessment.safe_for_user is False
    assert assessment.allergen_status == "blocked"
    assert assessment.matched_allergens == ("dairy", "egg", "gluten")
    assert assessment.reason_code == REASON_ALLERGEN_BLOCKED


def test_unsupported_user_allergens_fail_closed_even_on_empty_dish_allergens() -> None:
    # Mirrors Fish Fry (allergens=[]) for a user allergic to fish.
    assessment = SafetyGuardrailService.evaluate_dish(
        user_diet="nonveg",
        user_allergens=[],
        user_unsupported_allergens=["fish"],
        dish_id="D0900",
        dish_veg_type="nonveg",
        dish_jain_friendly=False,
        dish_allergens=[],
    )
    assert assessment.safe_for_user is False
    assert assessment.diet_compatible is True
    assert assessment.allergen_status == "unverifiable"
    assert assessment.matched_allergens == ()
    assert assessment.unsupported_allergens == ("fish",)
    assert assessment.reason_code == REASON_ALLERGEN_UNVERIFIABLE


def test_dish_allergens_null_distinguished_from_empty_array() -> None:
    # Empty array [] with no user allergens -> safe.
    empty_assessment = SafetyGuardrailService.evaluate_dish(
        user_diet="veg",
        user_allergens=[],
        user_unsupported_allergens=[],
        dish_id="D0400",
        dish_veg_type="veg",
        dish_jain_friendly=True,
        dish_allergens=[],
    )
    assert empty_assessment.safe_for_user is True
    assert empty_assessment.allergen_status == "safe"
    assert empty_assessment.reason_code is None

    # NULL allergens -> unverifiable even when user declares no allergens.
    null_no_user_allergens = SafetyGuardrailService.evaluate_dish(
        user_diet="veg",
        user_allergens=[],
        user_unsupported_allergens=[],
        dish_id="D0401",
        dish_veg_type="veg",
        dish_jain_friendly=True,
        dish_allergens=None,
    )
    assert null_no_user_allergens.safe_for_user is False
    assert null_no_user_allergens.diet_compatible is True
    assert null_no_user_allergens.allergen_status == "unverifiable"
    assert null_no_user_allergens.matched_allergens == ()
    assert null_no_user_allergens.reason_code == REASON_ALLERGEN_UNVERIFIABLE

    # NULL allergens when user has canonical allergen -> unverifiable.
    null_with_user_allergen = SafetyGuardrailService.evaluate_dish(
        user_diet="veg",
        user_allergens=["peanut"],
        user_unsupported_allergens=[],
        dish_id="D0402",
        dish_veg_type="veg",
        dish_jain_friendly=True,
        dish_allergens=None,
    )
    assert null_with_user_allergen.safe_for_user is False
    assert null_with_user_allergen.allergen_status == "unverifiable"
    assert null_with_user_allergen.reason_code == REASON_ALLERGEN_UNVERIFIABLE


def test_canonical_and_unsupported_allergens_together() -> None:
    # When a known canonical allergen matches, status is "blocked" (stronger than unverifiable),
    # while still retaining unsupported_allergens on the assessment.
    blocked = SafetyGuardrailService.evaluate_dish(
        user_diet="veg",
        user_allergens=["peanut"],
        user_unsupported_allergens=["sesame"],
        dish_id="D0763",
        dish_veg_type="veg",
        dish_jain_friendly=True,
        dish_allergens=["peanut"],
    )
    assert blocked.safe_for_user is False
    assert blocked.allergen_status == "blocked"
    assert blocked.matched_allergens == ("peanut",)
    assert blocked.unsupported_allergens == ("sesame",)
    assert blocked.reason_code == REASON_ALLERGEN_BLOCKED

    # When no canonical allergen matches, unsupported allergen still fails closed as unverifiable.
    unverifiable = SafetyGuardrailService.evaluate_dish(
        user_diet="veg",
        user_allergens=["peanut"],
        user_unsupported_allergens=["sesame"],
        dish_id="D0764",
        dish_veg_type="veg",
        dish_jain_friendly=True,
        dish_allergens=[],
    )
    assert unverifiable.safe_for_user is False
    assert unverifiable.allergen_status == "unverifiable"
    assert unverifiable.matched_allergens == ()
    assert unverifiable.unsupported_allergens == ("sesame",)
    assert unverifiable.reason_code == REASON_ALLERGEN_UNVERIFIABLE


@pytest.mark.parametrize(
    ("user_diet", "requested_diet", "expected"),
    [
        ("jain", None, "jain"),
        ("jain", "jain", "jain"),
        ("jain", "veg", "jain"),
        ("jain", "eggetarian", "jain"),
        ("jain", "nonveg", "jain"),
        ("veg", None, "veg"),
        ("veg", "jain", "jain"),
        ("veg", "veg", "veg"),
        ("veg", "eggetarian", "veg"),
        ("veg", "nonveg", "veg"),
        ("eggetarian", None, "eggetarian"),
        ("eggetarian", "jain", "jain"),
        ("eggetarian", "veg", "veg"),
        ("eggetarian", "eggetarian", "eggetarian"),
        ("eggetarian", "nonveg", "eggetarian"),
        ("nonveg", None, "nonveg"),
        ("nonveg", "jain", "jain"),
        ("nonveg", "veg", "veg"),
        ("nonveg", "eggetarian", "eggetarian"),
        ("nonveg", "nonveg", "nonveg"),
    ],
)
def test_resolve_effective_diet_never_loosens_profile_diet(
    user_diet: str,
    requested_diet: str | None,
    expected: str,
) -> None:
    assert (
        SafetyGuardrailService.resolve_effective_diet(user_diet, requested_diet)
        == expected
    )


def test_assessment_never_mutates_user_or_dish_records() -> None:
    user = SimpleNamespace(
        diet="veg",
        allergens=["Peanut", "dairy"],
        unsupported_allergens=["Sesame"],
    )
    dish = SimpleNamespace(
        id="D0003",
        veg_type="veg",
        jain_friendly=False,
        allergens=["tree_nut", "gluten"],
    )
    user_before = copy.deepcopy(user)
    dish_before = copy.deepcopy(dish)

    assessment = SafetyGuardrailService.assess_dish_for_user(
        user,  # type: ignore[arg-type]
        dish,  # type: ignore[arg-type]
        effective_diet="jain",
    )

    assert assessment.safe_for_user is False
    assert assessment.diet_compatible is False
    assert assessment.allergen_status == "unverifiable"
    assert assessment.reason_code == REASON_DIET_BLOCKED

    assert user.diet == user_before.diet
    assert user.allergens == user_before.allergens
    assert user.unsupported_allergens == user_before.unsupported_allergens
    assert dish.id == dish_before.id
    assert dish.veg_type == dish_before.veg_type
    assert dish.jain_friendly == dish_before.jain_friendly
    assert dish.allergens == dish_before.allergens


def test_assert_dish_safe_for_user_raises_exact_app_errors() -> None:
    safe_user = SimpleNamespace(diet="veg", allergens=[], unsupported_allergens=[])
    safe_dish = SimpleNamespace(
        id="D0001", veg_type="veg", jain_friendly=True, allergens=[]
    )
    ok = SafetyGuardrailService.assert_dish_safe_for_user(
        safe_user,  # type: ignore[arg-type]
        safe_dish,  # type: ignore[arg-type]
    )
    assert ok.safe_for_user is True

    # Allergen blocked error carries dish_id and matched_allergens
    peanut_user = SimpleNamespace(
        diet="veg", allergens=["peanut"], unsupported_allergens=[]
    )
    peanut_dish = SimpleNamespace(
        id="D0763", veg_type="veg", jain_friendly=True, allergens=["peanut"]
    )
    with pytest.raises(AppError) as exc_info:
        SafetyGuardrailService.assert_dish_safe_for_user(
            peanut_user,  # type: ignore[arg-type]
            peanut_dish,  # type: ignore[arg-type]
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == REASON_ALLERGEN_BLOCKED
    assert exc_info.value.details["dish_id"] == "D0763"
    assert exc_info.value.details["matched_allergens"] == ["peanut"]

    # Jain uncertainty error carries exact JAIN_COMPATIBILITY_UNCERTAIN
    jain_user = SimpleNamespace(diet="jain", allergens=[], unsupported_allergens=[])
    uncertain_dish = SimpleNamespace(
        id="D9999", veg_type="veg", jain_friendly=None, allergens=[]
    )
    with pytest.raises(AppError) as jain_exc:
        SafetyGuardrailService.assert_dish_safe_for_user(
            jain_user,  # type: ignore[arg-type]
            uncertain_dish,  # type: ignore[arg-type]
        )
    assert jain_exc.value.status_code == 422
    assert jain_exc.value.code == REASON_JAIN_COMPATIBILITY_UNCERTAIN
