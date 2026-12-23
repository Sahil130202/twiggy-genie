"""Unit tests for canonical SHA-256 cart snapshot hashing and lifecycle schedule validation."""

from types import SimpleNamespace
import uuid

import pytest

from app.core.config import Settings
from app.services.lifecycle_service import get_lifecycle_schedule
from app.services.order_service import compute_cart_snapshot_hash


def _sample_inputs() -> dict[str, object]:
    user_id = uuid.UUID("11111111-1111-4111-8111-111111111111")
    addr = SimpleNamespace(
        id=uuid.UUID("22222222-2222-4222-8222-222222222222"),
        label="Home",
        address_line="42 MG Road",
        city="Bengaluru",
        lat=12.96801,
        lng=77.58710,
    )
    ci1 = SimpleNamespace(dish_id="D0001", quantity=2)
    d1 = SimpleNamespace(
        id="D0001",
        price=200,
        veg_type="veg",
        jain_friendly=True,
        allergens=["gluten", "dairy"],
        is_available=True,
    )
    ci2 = SimpleNamespace(dish_id="D0002", quantity=1)
    d2 = SimpleNamespace(
        id="D0002",
        price=150,
        veg_type="veg",
        jain_friendly=False,
        allergens=[],
        is_available=True,
    )
    return {
        "user_id": user_id,
        "restaurant_id": "R001",
        "restaurant_is_open": True,
        "delivery_address": addr,
        "items": [(ci1, d1), (ci2, d2)],
        "subtotal_inr": 550,
        "delivery_fee_inr": 0,
        "tax_inr": 0,
        "grand_total_inr": 550,
        "user_diet": "veg",
        "user_allergens": ["peanut", "soy"],
        "user_unsupported_allergens": [],
        "user_budget_inr": 600,
        "request_max_total_inr": 700,
    }


def test_snapshot_hash_is_deterministic_across_ordering() -> None:
    base = _sample_inputs()
    h1 = compute_cart_snapshot_hash(**base)  # type: ignore[arg-type]
    assert len(h1) == 64

    # Reversed item order and reversed allergen order produce the exact same hash.
    reordered = _sample_inputs()
    items = list(reordered["items"])  # type: ignore[arg-type]
    items[0][1].allergens = ["dairy", "gluten"]
    reordered["items"] = list(reversed(items))
    reordered["user_allergens"] = ["soy", "peanut"]
    h2 = compute_cart_snapshot_hash(**reordered)  # type: ignore[arg-type]
    assert h1 == h2


def test_snapshot_hash_changes_for_every_security_relevant_mutation() -> None:
    base_hash = compute_cart_snapshot_hash(**_sample_inputs())  # type: ignore[arg-type]

    def _mutate(fn: object) -> str:
        data = _sample_inputs()
        fn(data)  # type: ignore[operator]
        return compute_cart_snapshot_hash(**data)  # type: ignore[arg-type]

    mutations = [
        ("user_id", lambda d: d.__setitem__("user_id", uuid.uuid4())),
        ("restaurant_id", lambda d: d.__setitem__("restaurant_id", "R002")),
        ("restaurant_is_open", lambda d: d.__setitem__("restaurant_is_open", False)),
        ("address_line", lambda d: setattr(d["delivery_address"], "address_line", "99 Indiranagar")),
        ("address_lat", lambda d: setattr(d["delivery_address"], "lat", 12.99999)),
        ("item_quantity", lambda d: setattr(d["items"][0][0], "quantity", 3)),
        ("item_price", lambda d: setattr(d["items"][0][1], "price", 205)),
        ("item_veg_type", lambda d: setattr(d["items"][0][1], "veg_type", "egg")),
        ("item_jain_false", lambda d: setattr(d["items"][0][1], "jain_friendly", False)),
        ("item_jain_none", lambda d: setattr(d["items"][0][1], "jain_friendly", None)),
        # Explicit NULL vs [] distinction!
        ("item_allergens_null_vs_empty", lambda d: setattr(d["items"][1][1], "allergens", None)),
        ("item_is_available", lambda d: setattr(d["items"][0][1], "is_available", False)),
        ("grand_total", lambda d: d.__setitem__("grand_total_inr", 551)),
        ("user_diet", lambda d: d.__setitem__("user_diet", "jain")),
        ("user_allergens", lambda d: d.__setitem__("user_allergens", ["peanut"])),
        ("user_unsupported_allergens", lambda d: d.__setitem__("user_unsupported_allergens", ["sesame"])),
        ("user_budget_inr", lambda d: d.__setitem__("user_budget_inr", 500)),
        ("request_max_total_inr", lambda d: d.__setitem__("request_max_total_inr", 650)),
    ]

    for label, mutator in mutations:
        mutated_hash = _mutate(mutator)
        assert mutated_hash != base_hash, f"Hash did not change on mutation: {label}"


def test_lifecycle_schedule_requires_strictly_increasing_offsets() -> None:
    default_sched = get_lifecycle_schedule(Settings())
    assert [s for s, _ in default_sched] == [
        "ACCEPTED",
        "PREPARING",
        "OUT_FOR_DELIVERY",
        "DELIVERED",
    ]
    with pytest.raises(ValueError):
        get_lifecycle_schedule(
            Settings(
                order_stage_accepted_sec=30,
                order_stage_preparing_sec=20,
                order_stage_ofd_sec=60,
                order_stage_delivered_sec=90,
            )
        )
