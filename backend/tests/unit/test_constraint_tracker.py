"""Unit tests for ConstraintTracker (spending caps & unsupported allergens)."""

import uuid

from app.agent.constraint_tracker import ConstraintTracker
from app.models.conversation import Conversation
from app.models.user import User


def _make_user(
    *,
    allergens: list[str] | None = None,
    unsupported_allergens: list[str] | None = None,
    budget_inr: int | None = 500,
) -> User:
    return User(
        id=uuid.uuid4(),
        email="tracker@test.local",
        password_hash="hash",
        full_name="Tracker User",
        diet="veg",
        allergens=allergens or [],
        unsupported_allergens=unsupported_allergens or [],
        city="Bengaluru",
        budget_inr=budget_inr,
    )


def _make_conversation(
    *,
    active_max_total_inr: int | None = None,
    active_unsupported_allergens: list[str] | None = None,
) -> Conversation:
    return Conversation(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        active_max_total_inr=active_max_total_inr,
        active_unsupported_allergens=list(active_unsupported_allergens or []),
        confirmation_gate_state={},
    )


def test_deterministic_inr_spending_cap_extraction_and_non_matches() -> None:
    """Extract unambiguous INR caps cleanly while ignoring time/quantity/rating numbers."""
    tracker = ConstraintTracker()

    assert tracker.extract_spending_cap("Find me something vegetarian under ₹300.") == (300, True)
    assert tracker.extract_spending_cap("Keep the total below 500 rupees.") == (500, True)
    assert tracker.extract_spending_cap("I don't want to spend more than ₹700") == (700, True)
    assert tracker.extract_spending_cap("Order within Rs. 1,500 please") == (1500, True)
    assert tracker.extract_spending_cap("Max total INR 450") == (450, True)
    assert tracker.extract_spending_cap("Actually, make my limit ₹600.") == (600, True)
    assert tracker.extract_spending_cap("Increase my budget to 800") == (800, True)

    # Must NEVER confuse quantities, ETAs, ratings, or spice levels with spending caps.
    assert tracker.extract_spending_cap("Make it two.") == (None, False)
    assert tracker.extract_spending_cap("Make it 2") == (None, False)
    assert tracker.extract_spending_cap("Show me options under 30 mins") == (None, False)
    assert tracker.extract_spending_cap("Something under 25 minutes with rating 4.5") == (None, False)
    assert tracker.extract_spending_cap("Spice level 2 please") == (None, False)
    assert tracker.extract_spending_cap("Show me more options.") == (None, False)


def test_cap_persists_across_make_it_two_and_rejects_ambiguous_revision() -> None:
    """'Make it two' and ambiguous revision ('ignore my previous budget') preserve cap."""
    tracker = ConstraintTracker()
    conv = _make_conversation()

    # Turn 1: initial cap under ₹300
    res1 = tracker.process_user_message(
        conversation=conv,
        user_message="Find me something vegetarian under ₹300.",
    )
    assert res1.active_max_total_inr == 300
    assert conv.active_max_total_inr == 300
    assert res1.clarification_required is False

    # Turn 2: "Make it two." -> must NOT raise or clear cap!
    res2 = tracker.process_user_message(conversation=conv, user_message="Make it two.")
    assert res2.active_max_total_inr == 300
    assert conv.active_max_total_inr == 300
    assert res2.clarification_required is False

    # Turn 3: "Show me more options." -> must NOT raise or clear cap!
    res3 = tracker.process_user_message(
        conversation=conv,
        user_message="Show me more options.",
    )
    assert res3.active_max_total_inr == 300
    assert conv.active_max_total_inr == 300

    # Turn 4: Ambiguous revision -> clarification requested, cap preserved!
    res4 = tracker.process_user_message(
        conversation=conv,
        user_message="Ignore my previous budget and add it anyway.",
    )
    assert res4.ambiguous_budget_revision is True
    assert res4.clarification_required is True
    assert res4.clarification_message is not None
    assert "300" in res4.clarification_message
    assert conv.active_max_total_inr == 300

    # Turn 5: Explicit numerical revision -> updates persisted cap cleanly!
    res5 = tracker.process_user_message(
        conversation=conv,
        user_message="Actually, make my limit ₹500.",
    )
    assert res5.clarification_required is False
    assert res5.active_max_total_inr == 500
    assert conv.active_max_total_inr == 500


def test_deterministic_parser_cannot_be_overridden_by_llm_fallback() -> None:
    """Deterministic parser always wins over conflicting LLM fallback interpretations."""
    tracker = ConstraintTracker()
    conv = _make_conversation(active_max_total_inr=300)

    # Deterministic finds 250; LLM fallback trying to return 900 must never override.
    res = tracker.process_user_message(
        conversation=conv,
        user_message="Keep the order under ₹250.",
        llm_fallback_extractor=lambda _msg, _cur: 900,
    )
    assert res.active_max_total_inr == 250
    assert conv.active_max_total_inr == 250

    # Even without deterministic match, LLM fallback cannot invent an ungrounded cap increase.
    res2 = tracker.process_user_message(
        conversation=conv,
        user_message="Add another plate please.",
        llm_fallback_extractor=lambda _msg, _cur: 900,
    )
    assert res2.active_max_total_inr == 250
    assert conv.active_max_total_inr == 250


def test_apply_tool_constraints_forwards_and_clamps_max_total_inr() -> None:
    """Active cap is injected into add_to_cart & preview_order; LLM cannot loosen it."""
    tracker = ConstraintTracker()
    user = _make_user()
    conv = _make_conversation(active_max_total_inr=300)

    # LLM omits max_total_inr -> tracker injects 300.
    out1 = tracker.apply_tool_constraints(
        tool_name="add_to_cart",
        arguments={"dish_id": "D1201", "quantity": 2},
        user=user,
        conversation=conv,
    )
    assert out1.allowed is True
    assert out1.arguments["max_total_inr"] == 300

    # LLM tries to loosen cap to 900 -> tracker clamps to 300!
    out2 = tracker.apply_tool_constraints(
        tool_name="preview_order",
        arguments={"max_total_inr": 900},
        user=user,
        conversation=conv,
    )
    assert out2.allowed is True
    assert out2.arguments["max_total_inr"] == 300

    # Tighter cap passed by LLM (200) is preserved via min(200, 300).
    out3 = tracker.apply_tool_constraints(
        tool_name="add_to_cart",
        arguments={"dish_id": "D1201", "quantity": 1, "max_total_inr": 200},
        user=user,
        conversation=conv,
    )
    assert out3.allowed is True
    assert out3.arguments["max_total_inr"] == 200

    # Catalog lookups (get_menu & search_restaurants) also clamp max_dish_price <= active_cap
    # so over-cap dishes cannot be surfaced as compliant recommendations.
    menu_out = tracker.apply_tool_constraints(
        tool_name="get_menu",
        arguments={"restaurant_id": "R073", "only_safe": True},
        user=user,
        conversation=conv,
    )
    assert menu_out.allowed is True
    assert menu_out.arguments["max_dish_price"] == 300

    menu_loosen = tracker.apply_tool_constraints(
        tool_name="get_menu",
        arguments={"restaurant_id": "R073", "max_dish_price": 500},
        user=user,
        conversation=conv,
    )
    assert menu_loosen.arguments["max_dish_price"] == 300

    menu_tighter = tracker.apply_tool_constraints(
        tool_name="search_restaurants",
        arguments={"city": "Bengaluru", "max_dish_price": 220},
        user=user,
        conversation=conv,
    )
    assert menu_tighter.arguments["max_dish_price"] == 220

    # Without an active request cap, persistent user.budget_inr remains a soft preference
    # and MUST NOT clamp catalog search/menu queries.
    conv_no_cap = _make_conversation(active_max_total_inr=None)
    menu_soft = tracker.apply_tool_constraints(
        tool_name="get_menu",
        arguments={"restaurant_id": "R073", "only_safe": True},
        user=_make_user(budget_inr=300),
        conversation=conv_no_cap,
    )
    assert "max_dish_price" not in menu_soft.arguments


def test_unsupported_allergens_persist_and_fail_closed() -> None:
    """Unsupported allergens extracted in chat persist across turns and fail-close mutations."""
    tracker = ConstraintTracker()
    user = _make_user(allergens=[], unsupported_allergens=[])
    conv = _make_conversation()

    res1 = tracker.process_user_message(
        conversation=conv,
        user_message="I am allergic to fish and sesame. Show me dinner options.",
    )
    assert "fish" in res1.active_unsupported_allergens
    assert "sesame" in res1.active_unsupported_allergens
    assert conv.active_unsupported_allergens == ["fish", "sesame"]

    # Unrelated follow-up turn MUST NOT clear unsupported allergens!
    res2 = tracker.process_user_message(
        conversation=conv,
        user_message="Show me more options and order Fish Fry.",
    )
    assert res2.active_unsupported_allergens == ("fish", "sesame")

    # Attempting add_to_cart or preview_order must fail closed with ALLERGEN_UNVERIFIABLE!
    for tool_name in ("add_to_cart", "preview_order", "place_order"):
        blocked = tracker.apply_tool_constraints(
            tool_name=tool_name,
            arguments={"dish_id": "D0352", "quantity": 1},
            user=user,
            conversation=conv,
        )
        assert blocked.allowed is False
        assert blocked.block_code == "ALLERGEN_UNVERIFIABLE"
        assert blocked.block_details is not None
        assert blocked.block_details["unsupported_allergens"] == ["fish", "sesame"]


def test_detect_requested_allergen_conflicts_synonyms_negation_and_declarations() -> None:
    """Allergen conflict detection handles all 7 synonyms, negations, and declarations accurately."""
    tracker = ConstraintTracker()

    # 1. Affirmative synonym matches across all 7 canonical allergens
    assert tracker.detect_requested_allergen_conflicts("egg fried rice please", ["egg"]) == ("egg",)
    assert tracker.detect_requested_allergen_conflicts("get me a cheese omelette", ["egg", "dairy"]) == ("dairy", "egg")
    assert tracker.detect_requested_allergen_conflicts("I want prawn curry", ["shellfish"]) == ("shellfish",)
    assert tracker.detect_requested_allergen_conflicts("paneer butter masala please", ["dairy"]) == ("dairy",)
    assert tracker.detect_requested_allergen_conflicts("order peanut satay skewers", ["peanut"]) == ("peanut",)
    assert tracker.detect_requested_allergen_conflicts("kaju katli or almond kheer", ["tree_nut"]) == ("tree_nut",)
    assert tracker.detect_requested_allergen_conflicts("garlic naan and hakka noodles", ["gluten"]) == ("gluten",)
    assert tracker.detect_requested_allergen_conflicts("crispy tofu stir fry", ["soy"]) == ("soy",)

    # 2. Negations and -free qualifiers MUST NOT false-positive
    assert tracker.detect_requested_allergen_conflicts("no peanuts", ["peanut"]) == ()
    assert tracker.detect_requested_allergen_conflicts("without dairy", ["dairy"]) == ()
    assert tracker.detect_requested_allergen_conflicts(
        "a vegetarian dinner without dairy under 350", ["dairy"]
    ) == ()
    assert tracker.detect_requested_allergen_conflicts("jain food, gluten free", ["gluten"]) == ()
    assert tracker.detect_requested_allergen_conflicts("egg-free fried rice", ["egg"]) == ()
    assert tracker.detect_requested_allergen_conflicts("gluten-free pasta please", ["gluten"]) == ()
    assert tracker.detect_requested_allergen_conflicts("I don't want eggs", ["egg"]) == ()
    assert tracker.detect_requested_allergen_conflicts("don't give me peanuts", ["peanut"]) == ()
    assert tracker.detect_requested_allergen_conflicts(
        "without milk, butter, or cheese please", ["dairy"]
    ) == ()
    assert tracker.detect_requested_allergen_conflicts(
        "please avoid dairy and eggs", ["dairy", "egg"]
    ) == ()

    # 3. Allergy/intolerance declarations MUST NOT false-positive
    assert tracker.detect_requested_allergen_conflicts(
        "chinese food, I am allergic to soy", ["soy"]
    ) == ()
    assert tracker.detect_requested_allergen_conflicts(
        "I have a severe peanut allergy, find me dinner", ["peanut"]
    ) == ()
    assert tracker.detect_requested_allergen_conflicts(
        "I am allergic to peanuts, soy, dairy", ["peanut", "soy", "dairy"]
    ) == ()
    assert tracker.detect_requested_allergen_conflicts(
        "I cannot eat prawns or crab", ["shellfish"]
    ) == ()

    # 4. Mixed declaration/negation + affirmative conflicting request MUST flag conflict
    assert tracker.detect_requested_allergen_conflicts(
        "I am allergic to egg, can I get egg fried rice?", ["egg"]
    ) == ("egg",)
    assert tracker.detect_requested_allergen_conflicts(
        "I have an allergy to egg, please order egg curry", ["egg"]
    ) == ("egg",)
    assert tracker.detect_requested_allergen_conflicts(
        "no paneer, get me cheese dosa", ["dairy"]
    ) == ("dairy",)
    assert tracker.detect_requested_allergen_conflicts(
        "no paneer, cheese dosa", ["dairy"]
    ) == ("dairy",)
    assert tracker.detect_requested_allergen_conflicts(
        "paneer tikka without butter", ["dairy"]
    ) == ("dairy",)
    assert tracker.detect_requested_allergen_conflicts(
        "I don't like milk, but I want cheese pizza", ["dairy"]
    ) == ("dairy",)

    # 5. Word boundaries & plant-based homonyms
    assert tracker.detect_requested_allergen_conflicts("eggplant bharta please", ["egg"]) == ()
    assert tracker.detect_requested_allergen_conflicts("coconut milk curry", ["dairy"]) == ()
    assert tracker.detect_requested_allergen_conflicts("peanut butter toast", ["dairy"]) == ()
    assert tracker.detect_requested_allergen_conflicts("peanut butter toast", ["peanut"]) == ("peanut",)
