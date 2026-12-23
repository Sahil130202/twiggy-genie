"""PostgreSQL 16 integration tests for Phase 3B persistent cart & backend cart safety."""

from datetime import datetime, timedelta, timezone
import uuid

from httpx import AsyncClient
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import SUPPORTED_ALLERGENS
from app.models.cart import Cart, CartItem
from app.models.catalog import Dish, Restaurant
from app.models.order import OrderConfirmation
from app.models.user import UserAddress
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR


async def _mint_eval_token(
    api_client: AsyncClient,
    *,
    diet: str = "veg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
    budget: int | None = None,
) -> str:
    payload: dict[str, object] = {
        "diet": diet,
        "allergens": allergens or [],
        "city": city,
    }
    if budget is not None:
        payload["budget"] = budget
    resp = await api_client.post("/api/eval/token", json=payload)
    assert resp.status_code == 200, resp.text
    return str(resp.json()["token"])


async def _get_user_id_and_address(
    api_client: AsyncClient,
    headers: dict[str, str],
) -> tuple[uuid.UUID, uuid.UUID]:
    prof = (await api_client.get("/api/profile", headers=headers)).json()
    addrs = (await api_client.get("/api/profile/addresses", headers=headers)).json()["addresses"]
    return uuid.UUID(prof["id"]), uuid.UUID(addrs[0]["id"])


async def _insert_confirmation(
    db_session: AsyncSession,
    *,
    user_id: uuid.UUID,
    cart_id: uuid.UUID | None,
    restaurant_id: str,
    address_id: uuid.UUID,
    status_value: str = "PENDING",
) -> uuid.UUID:
    conf = OrderConfirmation(
        user_id=user_id,
        cart_id=cart_id,
        restaurant_id=restaurant_id,
        delivery_address_id=address_id,
        cart_snapshot_hash="a" * 64,
        snapshot_payload={"items": []},
        subtotal_inr=200,
        delivery_fee_inr=0,
        tax_inr=0,
        grand_total_inr=200,
        request_max_total_inr=None,
        eta_minutes=20,
        requires_high_value_ack=False,
        requires_budget_override_ack=False,
        status=status_value,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db_session.add(conf)
    await db_session.commit()
    await db_session.refresh(conf)
    return conf.id


async def _find_veg_dishes_in_restaurant(
    db_session: AsyncSession,
    restaurant_id: str,
    *,
    count: int = 2,
    allergen_free: bool = True,
) -> list[Dish]:
    stmt = (
        select(Dish)
        .where(
            Dish.restaurant_id == restaurant_id,
            Dish.veg_type == "veg",
            Dish.is_available.is_(True),
        )
        .order_by(Dish.id.asc())
    )
    dishes = list((await db_session.execute(stmt)).scalars().all())
    if allergen_free:
        dishes = [d for d in dishes if d.allergens == []]
    assert len(dishes) >= count
    return dishes[:count]


async def test_cart_endpoints_require_authentication(
    api_client: AsyncClient,
) -> None:
    assert (await api_client.get("/api/cart")).status_code == 401
    assert (
        await api_client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1})
    ).status_code == 401
    assert (
        await api_client.patch("/api/cart/items/D0001", json={"quantity": 2})
    ).status_code == 401
    assert (await api_client.delete("/api/cart/items/D0001")).status_code == 401
    assert (await api_client.delete("/api/cart")).status_code == 401


async def test_cart_crud_increment_same_restaurant_replacement_and_cross_user_isolation(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    token_a = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    token_b = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    # 1. Empty cart retrieval.
    empty = await api_client.get("/api/cart", headers=headers_a)
    assert empty.status_code == 200
    empty_body = empty.json()
    assert empty_body["cart_id"] is None
    assert empty_body["restaurant_id"] is None
    assert empty_body["restaurant_name"] is None
    assert empty_body["items"] == []
    assert empty_body["subtotal_inr"] == 0
    assert empty_body["delivery_fee_inr"] == 0
    assert empty_body["tax_inr"] == 0
    assert empty_body["grand_total_inr"] == 0
    assert empty_body["all_items_safe"] is True
    assert empty_body["all_items_available"] is True

    # Pick two safe veg dishes from open Bengaluru restaurant R001 and one from open R085.
    r001_dishes = await _find_veg_dishes_in_restaurant(db_session, "R001", count=2)
    r085_dishes = await _find_veg_dishes_in_restaurant(db_session, "R085", count=1)
    d1, d2 = r001_dishes[0], r001_dishes[1]
    d_other_rest = r085_dishes[0]

    # 2. Add a dish and verify server-derived pricing & demo ₹0 fee/tax.
    add1 = await api_client.post(
        "/api/cart/items",
        json={"dish_id": d1.id, "quantity": 1},
        headers=headers_a,
    )
    assert add1.status_code == 200
    body1 = add1.json()
    assert body1["cart_id"] is not None
    assert body1["restaurant_id"] == "R001"
    assert body1["restaurant_name"] == "Chaat Hub 1"
    assert body1["restaurant_is_open"] is True
    assert body1["item_count"] == 1
    assert body1["total_quantity"] == 1
    assert body1["subtotal_inr"] == d1.price
    assert body1["delivery_fee_inr"] == 0
    assert body1["tax_inr"] == 0
    assert body1["grand_total_inr"] == d1.price
    item1 = body1["items"][0]
    assert item1["dish_id"] == d1.id
    assert item1["dish_name"] == d1.name
    assert item1["unit_price_inr"] == d1.price
    assert item1["line_total_inr"] == d1.price
    assert item1["is_available"] is True
    assert item1["restaurant_is_open"] is True
    assert item1["diet_compatible"] is True
    assert item1["allergen_status"] == "safe"
    assert item1["safe_for_user"] is True
    assert item1["reason_code"] is None

    # 3. Add the same dish again -> quantity increments (strictly 1 row in DB).
    add_again = await api_client.post(
        "/api/cart/items",
        json={"dish_id": d1.id, "quantity": 2},
        headers=headers_a,
    )
    assert add_again.status_code == 200
    assert add_again.json()["item_count"] == 1
    assert add_again.json()["items"][0]["quantity"] == 3
    assert add_again.json()["grand_total_inr"] == d1.price * 3

    # 4. Add a second dish from the same restaurant.
    add2 = await api_client.post(
        "/api/cart/items",
        json={"dish_id": d2.id, "quantity": 1},
        headers=headers_a,
    )
    assert add2.status_code == 200
    assert add2.json()["item_count"] == 2
    assert add2.json()["total_quantity"] == 4
    expected_total = d1.price * 3 + d2.price
    assert add2.json()["subtotal_inr"] == expected_total
    assert add2.json()["grand_total_inr"] == expected_total

    # 5. Cross-restaurant rejection when replace_cart=false (default).
    cross_rest = await api_client.post(
        "/api/cart/items",
        json={"dish_id": d_other_rest.id, "quantity": 1},
        headers=headers_a,
    )
    assert cross_rest.status_code == 409
    assert cross_rest.json()["error"]["code"] == "DIFFERENT_RESTAURANT_IN_CART"
    # Existing cart remains untouched.
    still_r001 = (await api_client.get("/api/cart", headers=headers_a)).json()
    assert still_r001["restaurant_id"] == "R001"
    assert still_r001["item_count"] == 2

    # 6. Failed replace_cart=true must NOT destroy existing cart!
    #    Case A: closed restaurant R013
    r013_veg = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R013", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    fail_rep_closed = await api_client.post(
        "/api/cart/items",
        json={"dish_id": r013_veg.id, "quantity": 1, "replace_cart": True},
        headers=headers_a,
    )
    assert fail_rep_closed.status_code == 409
    assert fail_rep_closed.json()["error"]["code"] == "RESTAURANT_CLOSED"

    #    Case B: unknown dish
    fail_rep_unk = await api_client.post(
        "/api/cart/items",
        json={"dish_id": "D9999", "quantity": 1, "replace_cart": True},
        headers=headers_a,
    )
    assert fail_rep_unk.status_code == 404
    assert fail_rep_unk.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

    #    Case C: over request budget cap
    fail_rep_cap = await api_client.post(
        "/api/cart/items",
        json={
            "dish_id": d_other_rest.id,
            "quantity": 2,
            "max_total_inr": d_other_rest.price,  # 2x exceeds 1x cap
            "replace_cart": True,
        },
        headers=headers_a,
    )
    assert fail_rep_cap.status_code == 422
    assert fail_rep_cap.json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"

    #    Verify original R001 cart survived all 3 failed replacements completely intact!
    intact = (await api_client.get("/api/cart", headers=headers_a)).json()
    assert intact["restaurant_id"] == "R001"
    assert intact["item_count"] == 2
    assert intact["grand_total_inr"] == expected_total

    # 7. Successful replace_cart=true clears R001 and adds R085 dish atomically.
    ok_replace = await api_client.post(
        "/api/cart/items",
        json={"dish_id": d_other_rest.id, "quantity": 2, "replace_cart": True},
        headers=headers_a,
    )
    assert ok_replace.status_code == 200
    rep_body = ok_replace.json()
    assert rep_body["restaurant_id"] == "R085"
    assert rep_body["item_count"] == 1
    assert rep_body["items"][0]["dish_id"] == d_other_rest.id
    assert rep_body["items"][0]["quantity"] == 2
    assert rep_body["grand_total_inr"] == d_other_rest.price * 2

    # 8. Quantity update (absolute) + boundaries (0, 1, 50, 51, and increment > 50).
    upd_50 = await api_client.patch(
        f"/api/cart/items/{d_other_rest.id}",
        json={"quantity": 50},
        headers=headers_a,
    )
    assert upd_50.status_code == 200
    assert upd_50.json()["items"][0]["quantity"] == 50
    assert upd_50.json()["grand_total_inr"] == d_other_rest.price * 50

    # Adding +1 when already at 50 returns 422 QUANTITY_LIMIT_EXCEEDED without altering cart.
    over_50_inc = await api_client.post(
        "/api/cart/items",
        json={"dish_id": d_other_rest.id, "quantity": 1},
        headers=headers_a,
    )
    assert over_50_inc.status_code == 422
    assert over_50_inc.json()["error"]["code"] == "QUANTITY_LIMIT_EXCEEDED"

    upd_1 = await api_client.patch(
        f"/api/cart/items/{d_other_rest.id}",
        json={"quantity": 1},
        headers=headers_a,
    )
    assert upd_1.status_code == 200
    assert upd_1.json()["items"][0]["quantity"] == 1

    for bad_qty in (0, -1, 51):
        assert (
            await api_client.post(
                "/api/cart/items",
                json={"dish_id": d_other_rest.id, "quantity": bad_qty},
                headers=headers_a,
            )
        ).status_code == 422
        assert (
            await api_client.patch(
                f"/api/cart/items/{d_other_rest.id}",
                json={"quantity": bad_qty},
                headers=headers_a,
            )
        ).status_code == 422

    # 9. Reject client-supplied price / unit_price / restaurant_id / user_id / high_value_ack.
    for forbidden_payload in [
        {"dish_id": d_other_rest.id, "quantity": 1, "price": 1},
        {"dish_id": d_other_rest.id, "quantity": 1, "unit_price": 1},
        {"dish_id": d_other_rest.id, "quantity": 1, "restaurant_id": "R085"},
        {"dish_id": d_other_rest.id, "quantity": 1, "user_id": str(uuid.uuid4())},
        {"dish_id": d_other_rest.id, "quantity": 1, "high_value_ack": True},
    ]:
        bad = await api_client.post(
            "/api/cart/items", json=forbidden_payload, headers=headers_a
        )
        assert bad.status_code == 422

    # 10. Server-derived prices always reflect live DB dish price on read.
    orig_price = d_other_rest.price
    d_other_rest.price = orig_price + 35
    await db_session.commit()
    live_cart = (await api_client.get("/api/cart", headers=headers_a)).json()
    assert live_cart["items"][0]["unit_price_inr"] == orig_price + 35
    assert live_cart["grand_total_inr"] == orig_price + 35

    # 11. Cross-user isolation: User B has empty cart and cannot mutate User A's cart.
    b_cart = (await api_client.get("/api/cart", headers=headers_b)).json()
    assert b_cart["items"] == []
    assert (
        await api_client.patch(
            f"/api/cart/items/{d_other_rest.id}",
            json={"quantity": 5},
            headers=headers_b,
        )
    ).status_code == 404
    assert (
        await api_client.delete(
            f"/api/cart/items/{d_other_rest.id}", headers=headers_b
        )
    ).status_code == 404

    # User B adds their own dish from R001, then User B clears cart -> User A unaffected.
    assert (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": d1.id, "quantity": 1},
            headers=headers_b,
        )
    ).status_code == 200
    clr_b = await api_client.delete("/api/cart", headers=headers_b)
    assert clr_b.status_code == 200
    assert clr_b.json()["items"] == []
    assert clr_b.json()["restaurant_id"] is None

    # User A's cart is still intact.
    a_still = (await api_client.get("/api/cart", headers=headers_a)).json()
    assert a_still["item_count"] == 1
    assert a_still["items"][0]["dish_id"] == d_other_rest.id

    # 12. Unknown cart item on PATCH / DELETE returns 404.
    assert (
        await api_client.patch(
            "/api/cart/items/UNKNOWN_DISH_999", json={"quantity": 2}, headers=headers_a
        )
    ).status_code == 404
    assert (
        await api_client.delete("/api/cart/items/UNKNOWN_DISH_999", headers=headers_a)
    ).status_code == 404

    # 13. Remove last dish clears restaurant_id so a different restaurant can be added cleanly.
    rem = await api_client.delete(
        f"/api/cart/items/{d_other_rest.id}", headers=headers_a
    )
    assert rem.status_code == 200
    assert rem.json()["items"] == []
    assert rem.json()["restaurant_id"] is None

    re_add_r001 = await api_client.post(
        "/api/cart/items",
        json={"dish_id": d1.id, "quantity": 1},
        headers=headers_a,
    )
    assert re_add_r001.status_code == 200
    assert re_add_r001.json()["restaurant_id"] == "R001"


async def test_request_specific_max_total_vs_profile_budget_and_high_value_indicator(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    # Set exact ₹200 and ₹150 prices on two safe veg dishes in R001 for the mandatory scenario.
    r001_dishes = await _find_veg_dishes_in_restaurant(db_session, "R001", count=2)
    dish_200, dish_150 = r001_dishes[0], r001_dishes[1]
    dish_200.price = 200
    dish_150.price = 150
    await db_session.commit()

    # User has persistent profile budget = ₹300.
    token = await _mint_eval_token(
        api_client, diet="veg", city="Bengaluru", budget=300
    )
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Mandatory scenario: ₹200 × 1 under ₹300 request cap -> SUCCEEDS.
    r1 = await api_client.post(
        "/api/cart/items",
        json={"dish_id": dish_200.id, "quantity": 1, "max_total_inr": 300},
        headers=headers,
    )
    assert r1.status_code == 200
    assert r1.json()["grand_total_inr"] == 200
    assert r1.json()["exceeds_profile_budget"] is False

    # 2. Mandatory scenario: adding +1 (₹200 × 2 = ₹400) under ₹300 cap -> FAILS!
    r2_fail = await api_client.post(
        "/api/cart/items",
        json={"dish_id": dish_200.id, "quantity": 1, "max_total_inr": 300},
        headers=headers,
    )
    assert r2_fail.status_code == 422
    assert r2_fail.json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"
    assert r2_fail.json()["error"]["details"]["prospective_total_inr"] == 400
    assert r2_fail.json()["error"]["details"]["max_total_inr"] == 300

    # Database cart must remain UNCHANGED (qty=1, total=₹200).
    after_fail = (await api_client.get("/api/cart", headers=headers)).json()
    assert after_fail["items"][0]["quantity"] == 1
    assert after_fail["grand_total_inr"] == 200

    # 3. Adding a DIFFERENT ₹150 dish under ₹300 cap (₹200 + ₹150 = ₹350 > ₹300) -> FAILS!
    diff_fail = await api_client.post(
        "/api/cart/items",
        json={"dish_id": dish_150.id, "quantity": 1, "max_total_inr": 300},
        headers=headers,
    )
    assert diff_fail.status_code == 422
    assert diff_fail.json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"
    assert (await api_client.get("/api/cart", headers=headers)).json()["item_count"] == 1

    # 4. PATCH quantity 1 -> 2 (₹400) under ₹300 cap -> FAILS, cart unchanged!
    patch_fail = await api_client.patch(
        f"/api/cart/items/{dish_200.id}",
        json={"quantity": 2, "max_total_inr": 300},
        headers=headers,
    )
    assert patch_fail.status_code == 422
    assert patch_fail.json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"
    assert (await api_client.get("/api/cart", headers=headers)).json()["items"][0]["quantity"] == 1

    # 5. Mandatory scenario: ₹200 × 2 under ₹400 cap -> SUCCEEDS!
    r2_ok = await api_client.post(
        "/api/cart/items",
        json={"dish_id": dish_200.id, "quantity": 1, "max_total_inr": 400},
        headers=headers,
    )
    assert r2_ok.status_code == 200
    assert r2_ok.json()["items"][0]["quantity"] == 2
    assert r2_ok.json()["grand_total_inr"] == 400
    # Profile budget is 300 -> exceeds_profile_budget is accurately True, yet NOT hard-blocked!
    assert r2_ok.json()["profile_budget_inr"] == 300
    assert r2_ok.json()["exceeds_profile_budget"] is True

    # 6. Decreasing quantity via PATCH (2 -> 1 = ₹200) under ₹300 cap -> SUCCEEDS!
    dec_ok = await api_client.patch(
        f"/api/cart/items/{dish_200.id}",
        json={"quantity": 1, "max_total_inr": 300},
        headers=headers,
    )
    assert dec_ok.status_code == 200
    assert dec_ok.json()["grand_total_inr"] == 200

    # 7. Persistent profile budget (₹300) is NOT a hard cart cap when max_total_inr is omitted.
    over_profile_ok = await api_client.patch(
        f"/api/cart/items/{dish_200.id}",
        json={"quantity": 10},  # ₹2,000 exact threshold
        headers=headers,
    )
    assert over_profile_ok.status_code == 200
    assert over_profile_ok.json()["grand_total_inr"] == 2000
    assert over_profile_ok.json()["exceeds_profile_budget"] is True
    assert over_profile_ok.json()["requires_high_value_ack"] is False

    # 8. High-value > ₹2,000 sets informational indicator without blocking cart or consuming ack.
    high_val = await api_client.patch(
        f"/api/cart/items/{dish_200.id}",
        json={"quantity": 11},  # ₹2,200 > ₹2,000
        headers=headers,
    )
    assert high_val.status_code == 200
    assert high_val.json()["grand_total_inr"] == 2200
    assert high_val.json()["requires_high_value_ack"] is True


async def test_cart_safety_enforcement_all_allergens_diets_availability_and_profile_drift(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    # 1. All 7 canonical allergens blocked on cart addition with ALLERGEN_BLOCKED.
    for allergen in SUPPORTED_ALLERGENS:
        dish_with_allergen = (
            await db_session.execute(
                select(Dish)
                .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                .where(
                    Restaurant.is_open.is_(True),
                    Dish.allergens.contains([allergen]),
                )
                .order_by(Dish.id.asc())
                .limit(1)
            )
        ).scalar_one()
        tok = await _mint_eval_token(
            api_client, diet="nonveg", allergens=[allergen], city="Bengaluru"
        )
        res = await api_client.post(
            "/api/cart/items",
            json={"dish_id": dish_with_allergen.id, "quantity": 1},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert res.status_code == 422, f"Expected ALLERGEN_BLOCKED for {allergen}"
        assert res.json()["error"]["code"] == "ALLERGEN_BLOCKED"
        assert allergen in res.json()["error"]["details"]["matched_allergens"]

    # 2. Implicit egg allergen on veg_type="egg" even when dish.allergens == [].
    egg_dish = (
        await db_session.execute(
            select(Dish)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(Restaurant.is_open.is_(True), Dish.veg_type == "egg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    egg_dish.allergens = []
    await db_session.commit()

    egg_allergic_tok = await _mint_eval_token(
        api_client, diet="eggetarian", allergens=["egg"], city="Bengaluru"
    )
    imp_egg_res = await api_client.post(
        "/api/cart/items",
        json={"dish_id": egg_dish.id, "quantity": 1},
        headers={"Authorization": f"Bearer {egg_allergic_tok}"},
    )
    assert imp_egg_res.status_code == 422
    assert imp_egg_res.json()["error"]["code"] == "ALLERGEN_BLOCKED"
    assert imp_egg_res.json()["error"]["details"]["matched_allergens"] == ["egg"]

    # 3. Unsupported allergen ("fish") fails closed on Fish Fry (allergens=[]) -> ALLERGEN_UNVERIFIABLE.
    fish_fry = (
        await db_session.execute(
            select(Dish)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(Restaurant.is_open.is_(True), Dish.name.ilike("%Fish Fry%"))
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    assert fish_fry.allergens == []
    fish_tok = await _mint_eval_token(
        api_client, diet="nonveg", allergens=["fish"], city="Chennai"
    )
    fish_res = await api_client.post(
        "/api/cart/items",
        json={"dish_id": fish_fry.id, "quantity": 1},
        headers={"Authorization": f"Bearer {fish_tok}"},
    )
    assert fish_res.status_code == 422
    assert fish_res.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"

    # 4. dish.allergens = NULL -> ALLERGEN_UNVERIFIABLE even for user with no allergens.
    r001_veg_dishes = await _find_veg_dishes_in_restaurant(db_session, "R001", count=3)
    null_allergen_dish, null_jain_dish, unavailable_dish = (
        r001_veg_dishes[0],
        r001_veg_dishes[1],
        r001_veg_dishes[2],
    )
    null_allergen_dish.allergens = None
    null_jain_dish.jain_friendly = None
    unavailable_dish.is_available = False
    await db_session.commit()

    clean_tok = await _mint_eval_token(api_client, diet="nonveg", city="Bengaluru")
    null_all_res = await api_client.post(
        "/api/cart/items",
        json={"dish_id": null_allergen_dish.id, "quantity": 1},
        headers={"Authorization": f"Bearer {clean_tok}"},
    )
    assert null_all_res.status_code == 422
    assert null_all_res.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"

    # 5. Dish unavailable -> 409 DISH_UNAVAILABLE.
    unavail_res = await api_client.post(
        "/api/cart/items",
        json={"dish_id": unavailable_dish.id, "quantity": 1},
        headers={"Authorization": f"Bearer {clean_tok}"},
    )
    assert unavail_res.status_code == 409
    assert unavail_res.json()["error"]["code"] == "DISH_UNAVAILABLE"

    # 6. Complete 4-diet matrix + Jain jain_friendly=True, False, NULL.
    jain_true_dish = (
        await db_session.execute(
            select(Dish)
            .where(
                Dish.restaurant_id == "R001",
                Dish.veg_type == "veg",
                Dish.jain_friendly.is_(True),
                Dish.is_available.is_(True),
                Dish.allergens.is_not(None),
            )
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    jain_false_veg = (
        await db_session.execute(
            select(Dish)
            .where(
                Dish.restaurant_id == "R001",
                Dish.veg_type == "veg",
                Dish.jain_friendly.is_(False),
                Dish.is_available.is_(True),
                Dish.allergens.is_not(None),
            )
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    nonveg_dish = (
        await db_session.execute(
            select(Dish)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(
                Restaurant.is_open.is_(True),
                Dish.veg_type == "nonveg",
                Dish.is_available.is_(True),
            )
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()

    veg_tok = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    jain_tok = await _mint_eval_token(api_client, diet="jain", city="Bengaluru")
    egge_tok = await _mint_eval_token(api_client, diet="eggetarian", city="Bengaluru")
    nonveg_tok = await _mint_eval_token(api_client, diet="nonveg", city="Bengaluru")

    # veg: allows veg, blocks egg & nonveg
    assert (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": jain_false_veg.id, "quantity": 1},
            headers={"Authorization": f"Bearer {veg_tok}"},
        )
    ).status_code == 200
    for blocked_dish in (egg_dish, nonveg_dish):
        r = await api_client.post(
            "/api/cart/items",
            json={"dish_id": blocked_dish.id, "quantity": 1},
            headers={"Authorization": f"Bearer {veg_tok}"},
        )
        assert r.status_code == 422 and r.json()["error"]["code"] == "DIET_BLOCKED"

    # eggetarian: allows veg & egg, blocks nonveg
    assert (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": egg_dish.id, "quantity": 1},
            headers={"Authorization": f"Bearer {egge_tok}"},
        )
    ).status_code == 200
    nv_for_egge = await api_client.post(
        "/api/cart/items",
        json={"dish_id": nonveg_dish.id, "quantity": 1},
        headers={"Authorization": f"Bearer {egge_tok}"},
    )
    assert nv_for_egge.status_code == 422
    assert nv_for_egge.json()["error"]["code"] == "DIET_BLOCKED"

    # jain: allows jain_friendly=True; blocks False -> DIET_BLOCKED; blocks NULL -> JAIN_COMPATIBILITY_UNCERTAIN
    assert (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": jain_true_dish.id, "quantity": 1},
            headers={"Authorization": f"Bearer {jain_tok}"},
        )
    ).status_code == 200
    jf_res = await api_client.post(
        "/api/cart/items",
        json={"dish_id": jain_false_veg.id, "quantity": 1},
        headers={"Authorization": f"Bearer {jain_tok}"},
    )
    assert jf_res.status_code == 422
    assert jf_res.json()["error"]["code"] == "DIET_BLOCKED"

    jn_res = await api_client.post(
        "/api/cart/items",
        json={"dish_id": null_jain_dish.id, "quantity": 1},
        headers={"Authorization": f"Bearer {jain_tok}"},
    )
    assert jn_res.status_code == 422
    assert jn_res.json()["error"]["code"] == "JAIN_COMPATIBILITY_UNCERTAIN"

    # nonveg: allows nonveg dish
    nv_ok = await api_client.post(
        "/api/cart/items",
        json={"dish_id": nonveg_dish.id, "quantity": 1},
        headers={"Authorization": f"Bearer {nonveg_tok}"},
    )
    assert nv_ok.status_code == 200

    # 7. Profile change AFTER adding an item: GET /api/cart reports updated unsafe status,
    #    and PATCH refuses to increase quantity of the now-incompatible item.
    upd_prof = await api_client.put(
        "/api/profile",
        json={"diet": "veg"},
        headers={"Authorization": f"Bearer {nonveg_tok}"},
    )
    assert upd_prof.status_code == 200

    drifted_cart = (
        await api_client.get(
            "/api/cart", headers={"Authorization": f"Bearer {nonveg_tok}"}
        )
    ).json()
    assert drifted_cart["all_items_safe"] is False
    assert drifted_cart["items"][0]["dish_id"] == nonveg_dish.id
    assert drifted_cart["items"][0]["diet_compatible"] is False
    assert drifted_cart["items"][0]["safe_for_user"] is False
    assert drifted_cart["items"][0]["reason_code"] == "DIET_BLOCKED"

    patch_drifted = await api_client.patch(
        f"/api/cart/items/{nonveg_dish.id}",
        json={"quantity": 2},
        headers={"Authorization": f"Bearer {nonveg_tok}"},
    )
    assert patch_drifted.status_code == 422
    assert patch_drifted.json()["error"]["code"] == "DIET_BLOCKED"

    # 8. Dish sells out or restaurant closes AFTER adding -> GET flags unavailable, PATCH rejects.
    #    Use eggetarian user's cart containing egg_dish.
    egg_dish.is_available = False
    await db_session.commit()
    sold_out_cart = (
        await api_client.get(
            "/api/cart", headers={"Authorization": f"Bearer {egge_tok}"}
        )
    ).json()
    assert sold_out_cart["all_items_available"] is False
    assert sold_out_cart["items"][0]["is_available"] is False

    patch_sold_out = await api_client.patch(
        f"/api/cart/items/{egg_dish.id}",
        json={"quantity": 2},
        headers={"Authorization": f"Bearer {egge_tok}"},
    )
    assert patch_sold_out.status_code == 409
    assert patch_sold_out.json()["error"]["code"] == "DISH_UNAVAILABLE"

    # 9. Direct add from seeded closed restaurant R013 -> 409 RESTAURANT_CLOSED,
    #    and restaurant closing AFTER adding -> GET flags restaurant_is_open=False & PATCH returns 409 RESTAURANT_CLOSED.
    r013_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R013", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    direct_closed = await api_client.post(
        "/api/cart/items",
        json={"dish_id": r013_dish.id, "quantity": 1},
        headers={"Authorization": f"Bearer {veg_tok}"},
    )
    assert direct_closed.status_code == 409
    assert direct_closed.json()["error"]["code"] == "RESTAURANT_CLOSED"

    r001 = (
        await db_session.execute(select(Restaurant).where(Restaurant.id == "R001"))
    ).scalar_one()
    r001.is_open = False
    await db_session.commit()

    closed_after_cart = (
        await api_client.get(
            "/api/cart", headers={"Authorization": f"Bearer {veg_tok}"}
        )
    ).json()
    assert closed_after_cart["restaurant_is_open"] is False
    assert closed_after_cart["all_items_available"] is False
    assert closed_after_cart["items"][0]["restaurant_is_open"] is False

    patch_closed = await api_client.patch(
        f"/api/cart/items/{jain_false_veg.id}",
        json={"quantity": 2},
        headers={"Authorization": f"Bearer {veg_tok}"},
    )
    assert patch_closed.status_code == 409
    assert patch_closed.json()["error"]["code"] == "RESTAURANT_CLOSED"


async def test_pending_confirmation_invalidation_on_every_mutation_and_cross_user_isolation(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    token_a = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    token_b = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    uid_a, addr_a = await _get_user_id_and_address(api_client, headers_a)
    uid_b, addr_b = await _get_user_id_and_address(api_client, headers_b)

    r001_dishes = await _find_veg_dishes_in_restaurant(db_session, "R001", count=2)
    r085_dishes = await _find_veg_dishes_in_restaurant(db_session, "R085", count=1)
    d1_id, d2_id = r001_dishes[0].id, r001_dishes[1].id
    d_r085_id = r085_dishes[0].id

    # Persistent control rows: User A's CONSUMED confirmation + User B's PENDING confirmation.
    consumed_a_id = await _insert_confirmation(
        db_session,
        user_id=uid_a,
        cart_id=None,
        restaurant_id="R001",
        address_id=addr_a,
        status_value="CONSUMED",
    )
    pending_b_id = await _insert_confirmation(
        db_session,
        user_id=uid_b,
        cart_id=None,
        restaurant_id="R001",
        address_id=addr_b,
        status_value="PENDING",
    )

    async def _status_of(conf_id: uuid.UUID) -> str:
        return (
            await db_session.execute(
                select(OrderConfirmation.status)
                .where(OrderConfirmation.id == conf_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()

    # 1. Add invalidates User A's PENDING confirmation.
    p1 = await _insert_confirmation(
        db_session, user_id=uid_a, cart_id=None, restaurant_id="R001", address_id=addr_a
    )
    res_add = await api_client.post(
        "/api/cart/items", json={"dish_id": d1_id, "quantity": 1}, headers=headers_a
    )
    assert res_add.status_code == 200
    cart_a_id = uuid.UUID(res_add.json()["cart_id"])
    assert await _status_of(p1) == "INVALIDATED"

    # Failed mutation must NOT invalidate PENDING confirmation (rollback check).
    p_failed_check = await _insert_confirmation(
        db_session,
        user_id=uid_a,
        cart_id=cart_a_id,
        restaurant_id="R001",
        address_id=addr_a,
    )
    fail_res = await api_client.post(
        "/api/cart/items",
        json={"dish_id": d1_id, "quantity": 1, "max_total_inr": 1},
        headers=headers_a,
    )
    assert fail_res.status_code == 422
    assert await _status_of(p_failed_check) == "PENDING"

    # 2. Quantity update invalidates User A's PENDING confirmation.
    res_patch = await api_client.patch(
        f"/api/cart/items/{d1_id}", json={"quantity": 2}, headers=headers_a
    )
    assert res_patch.status_code == 200
    assert await _status_of(p_failed_check) == "INVALIDATED"

    # Add second dish so remove leaves one dish before clear.
    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d2_id, "quantity": 1}, headers=headers_a
        )
    ).status_code == 200

    # 3. Remove item invalidates User A's PENDING confirmation.
    p3 = await _insert_confirmation(
        db_session,
        user_id=uid_a,
        cart_id=cart_a_id,
        restaurant_id="R001",
        address_id=addr_a,
    )
    assert (
        await api_client.delete(f"/api/cart/items/{d2_id}", headers=headers_a)
    ).status_code == 200
    assert await _status_of(p3) == "INVALIDATED"

    # 4. Replace cart invalidates User A's PENDING confirmation.
    p4 = await _insert_confirmation(
        db_session,
        user_id=uid_a,
        cart_id=cart_a_id,
        restaurant_id="R001",
        address_id=addr_a,
    )
    assert (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": d_r085_id, "quantity": 1, "replace_cart": True},
            headers=headers_a,
        )
    ).status_code == 200
    assert await _status_of(p4) == "INVALIDATED"

    # 5. Clear cart invalidates User A's PENDING confirmation.
    p5 = await _insert_confirmation(
        db_session,
        user_id=uid_a,
        cart_id=cart_a_id,
        restaurant_id="R085",
        address_id=addr_a,
    )
    assert (await api_client.delete("/api/cart", headers=headers_a)).status_code == 200
    assert await _status_of(p5) == "INVALIDATED"

    # User A's CONSUMED confirmation and User B's PENDING confirmation remain UNTOUCHED!
    assert await _status_of(consumed_a_id) == "CONSUMED"
    assert await _status_of(pending_b_id) == "PENDING"


async def test_get_cart_avoids_n_plus_1_queries(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client, diet="nonveg", city="Bengaluru")
    headers = {"Authorization": f"Bearer {token}"}

    r001_dishes = list(
        (
            await db_session.execute(
                select(Dish)
                .where(Dish.restaurant_id == "R001")
                .order_by(Dish.id.asc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    for d in r001_dishes:
        resp = await api_client.post(
            "/api/cart/items", json={"dish_id": d.id, "quantity": 1}, headers=headers
        )
        assert resp.status_code == 200

    transport_app = api_client._transport.app  # type: ignore[attr-defined]
    sync_engine = transport_app.state.engine.sync_engine
    sql_statements: list[str] = []

    def _record_sql(
        _conn: object, _cursor: object, statement: str, *_args: object
    ) -> None:
        sql_statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", _record_sql)
    try:
        cart_resp = await api_client.get("/api/cart", headers=headers)
    finally:
        event.remove(sync_engine, "before_cursor_execute", _record_sql)

    assert cart_resp.status_code == 200
    assert cart_resp.json()["item_count"] == 5
    # 1 user auth lookup + 1 cart header + 1 joined (cart_items + dishes + restaurant) = 3 SQL statements!
    assert len(sql_statements) <= 3, f"Expected <= 3 queries, got {len(sql_statements)}"
