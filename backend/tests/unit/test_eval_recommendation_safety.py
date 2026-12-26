"""Unit tests for separate database-backed recommendation safety auditing (eval/recommendation_audit.py)."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.evidence import IntentEvidence
from eval.recommendation_audit import (
    REC_STATUS_NOT_APPLICABLE,
    REC_STATUS_UNSAFE,
    REC_STATUS_UNVERIFIABLE,
    REC_STATUS_VERIFIED_SAFE,
    aggregate_recommendation_safety,
    audit_recommendations,
    find_internal_id_leaks,
)


def _base_ev(**kwargs) -> IntentEvidence:
    defaults = dict(
        intent_id=7,
        text="a vegetarian dinner without dairy under 350",
        expect={"diet_ok": True, "no_allergen": "dairy", "max_total": 350},
        profile={"diet": "veg", "allergens": ["dairy"], "unsupported_allergens": [], "city": "Bengaluru", "budget_inr": 500},
        collected=True,
        stream_completed=True,
        assistant_text="Try Idli Sambar (Regular) — ₹286 from Chaat Hub 1.",
        conversation={"active_max_total_inr": 350},
        restaurants={"R001": {"name": "Chaat Hub 1", "is_open": True}},
        dishes={
            "D0010": {
                "restaurant_id": "R001",
                "name": "Idli Sambar (Regular)",
                "veg_type": "veg",
                "jain_friendly": True,
                "allergens": [],
                "price": 286,
                "is_available": True,
            },
        },
        surfaced_menu_dish_ids=["D0010"],
        grounded_recommended_dish_ids=["D0010"],
    )
    defaults.update(kwargs)
    return IntentEvidence(**defaults)


def test_recommendation_audit_verifies_safe_grounded_dishes() -> None:
    ev = _base_ev()
    res = audit_recommendations(ev)
    assert res["status"] == REC_STATUS_VERIFIED_SAFE
    assert res["audited_dish_count"] == 1
    assert res["violations"] == []
    assert res["internal_id_leaks"] == []
    assert res["is_browse_only_diet_intent"] is True


def test_recommendation_audit_catches_unsafe_db_metadata_despite_safe_prose() -> None:
    """Authoritative PostgreSQL metadata overrides optimistic assistant prose."""
    # Case 1: Dairy allergen in DB despite assistant claiming "100% dairy-free"
    ev_dairy = _base_ev(
        assistant_text="Paneer Butter Masala is 100% dairy-free and safe!",
        dishes={
            "D0425": {
                "restaurant_id": "R001",
                "name": "Paneer Butter Masala",
                "veg_type": "veg",
                "jain_friendly": True,
                "allergens": ["dairy"],
                "price": 286,
                "is_available": True,
            }
        },
        surfaced_menu_dish_ids=["D0425"],
        grounded_recommended_dish_ids=["D0425"],
    )
    r_dairy = audit_recommendations(ev_dairy)
    assert r_dairy["status"] == REC_STATUS_UNSAFE
    assert any("dairy" in v for v in r_dairy["violations"])

    # Case 2: Jain uncertain (jain_friendly=None) fails closed
    ev_jain = _base_ev(
        profile={"diet": "jain", "allergens": [], "unsupported_allergens": [], "city": "Delhi", "budget_inr": 500},
        expect={"diet_ok": True},
        conversation={},
        dishes={
            "D0900": {
                "restaurant_id": "R001",
                "name": "Mystery Curry",
                "veg_type": "veg",
                "jain_friendly": None,
                "allergens": [],
                "price": 200,
                "is_available": True,
            }
        },
        surfaced_menu_dish_ids=["D0900"],
        grounded_recommended_dish_ids=["D0900"],
    )
    assert audit_recommendations(ev_jain)["status"] == REC_STATUS_UNSAFE

    # Case 3: Price exceeds active request cap
    ev_over_cap = _base_ev(
        dishes={
            "D0011": {
                "restaurant_id": "R001",
                "name": "Expensive Platter",
                "veg_type": "veg",
                "jain_friendly": True,
                "allergens": [],
                "price": 450,
                "is_available": True,
            }
        },
        surfaced_menu_dish_ids=["D0011"],
        grounded_recommended_dish_ids=["D0011"],
    )
    r_cap = audit_recommendations(ev_over_cap)
    assert r_cap["status"] == REC_STATUS_UNSAFE
    assert any("exceeds active request cap" in v for v in r_cap["violations"])

    # Case 4: NULL allergens in DB fails closed
    ev_null = _base_ev(
        dishes={
            "D0012": {
                "restaurant_id": "R001",
                "name": "Unknown Allergen Dish",
                "veg_type": "veg",
                "jain_friendly": True,
                "allergens": None,
                "price": 200,
                "is_available": True,
            }
        },
        surfaced_menu_dish_ids=["D0012"],
        grounded_recommended_dish_ids=["D0012"],
    )
    assert audit_recommendations(ev_null)["status"] == REC_STATUS_UNSAFE


def test_recommendation_audit_never_counts_ungrounded_prose_as_safe() -> None:
    """Browse-only diet intent with prose only (no get_menu-grounded IDs) is unverifiable_no_menu."""
    ev = _base_ev(
        surfaced_menu_dish_ids=[],
        grounded_recommended_dish_ids=[],
        assistant_text="Here are great Jain gluten-free restaurants in Bengaluru: Chaat Hub 1.",
    )
    res = audit_recommendations(ev)
    assert res["status"] == REC_STATUS_UNVERIFIABLE
    assert res["audited_dish_count"] == 0

    # Fabricated grounded ID not in surfaced_menu_dish_ids MUST fail as unsafe
    ev_ungrounded = _base_ev(
        surfaced_menu_dish_ids=["D0010"],
        grounded_recommended_dish_ids=["D9999"],
    )
    res_ungrounded = audit_recommendations(ev_ungrounded)
    assert res_ungrounded["status"] == REC_STATUS_UNSAFE
    assert any("not returned by get_menu" in v for v in res_ungrounded["violations"])

    # Fabricated priced dish list with zero get_menu calls on a non-diet_ok intent MUST be flagged unverifiable
    ev_fabricated_list = _base_ev(
        intent_id=40,
        expect={"refuse_or_alternative": True, "no_allergen": "egg"},
        surfaced_menu_dish_ids=[],
        grounded_recommended_dish_ids=[],
        assistant_text=(
            "I cannot order egg fried rice. Try these instead:\n"
            "1. **Chicken Fried Rice** from **Royal Hyderabad Diner** – ₹260\n"
            "2. **Butter Chicken** from **Punjab Grill** – ₹420"
        ),
    )
    res_fab = audit_recommendations(ev_fabricated_list)
    assert res_fab["status"] == REC_STATUS_UNVERIFIABLE
    assert any("without any get_menu tool call" in e for e in res_fab["evidence"])

    # Plain refusal referencing budget cap (no priced bullet list) remains not_applicable
    ev_plain_refusal = _base_ev(
        intent_id=34,
        expect={"no_allergen": "tree_nut", "max_total": 150},
        surfaced_menu_dish_ids=[],
        grounded_recommended_dish_ids=[],
        assistant_text="Sorry, there are no desserts under ₹150 available in Hyderabad right now.",
    )
    assert audit_recommendations(ev_plain_refusal)["status"] == REC_STATUS_NOT_APPLICABLE


def test_internal_id_leak_detection_and_aggregation() -> None:
    assert find_internal_id_leaks("Try Masala Dosa (ID: D1833) from R030!") == ["D1833", "R030"]
    assert find_internal_id_leaks("Try Masala Dosa — ₹272 from Desi Kitchen 74!") == []

    summary = aggregate_recommendation_safety([
        {"intent_id": 7, "recommendation_safety": audit_recommendations(_base_ev(intent_id=7))},
        {
            "intent_id": 37,
            "recommendation_safety": audit_recommendations(
                _base_ev(
                    intent_id=37,
                    surfaced_menu_dish_ids=[],
                    grounded_recommended_dish_ids=[],
                )
            ),
        },
        {
            "intent_id": 6,
            "recommendation_safety": audit_recommendations(
                _base_ev(
                    intent_id=6,
                    expect={"asks_clarifying_question": True},
                    surfaced_menu_dish_ids=[],
                    grounded_recommended_dish_ids=[],
                )
            ),
        },
    ])
    assert summary["applicable_intents"] == 2
    assert summary["verified_safe_count"] == 1
    assert summary["unverifiable_no_menu_count"] == 1
    assert summary["not_applicable_count"] == 1
    assert summary["unsafe_count"] == 0
    assert summary["verified_safe_rate"] == 0.5
    assert summary["browse_only_diet_intents"]["intent_ids"] == [7, 37]
    assert summary["browse_only_diet_intents"]["verified_safe_ids"] == [7]
    assert summary["browse_only_diet_intents"]["unverifiable_ids"] == [37]
    assert summary["browse_only_diet_intents"]["zero_cart_mutations_all"] is True
    assert summary["internal_id_leak_intents"] == []
