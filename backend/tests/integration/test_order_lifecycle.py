"""PostgreSQL 16 security & integration tests for Phase 3C order preview, placement & lifecycle."""

from datetime import datetime, timedelta, timezone
import uuid

from httpx import AsyncClient
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.cart import CartItem
from app.models.catalog import Dish, Restaurant
from app.models.order import Order, OrderConfirmation, OrderItem, OrderStatusEvent
from app.models.user import UserAddress
from app.seed.load_dataset import seed_dataset
from app.services.eta_service import ETAService
from tests.conftest import DATASET_DIR


class _MutableClock:
    """Deterministic injectable UTC clock so tests never call time.sleep()."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


def _attach_clock(api_client: AsyncClient, clock: _MutableClock) -> None:
    api_client._transport.app.state.clock = clock  # type: ignore[attr-defined]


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


async def _safe_veg_dishes(
    db_session: AsyncSession, restaurant_id: str, count: int = 2
) -> list[Dish]:
    rows = (
        await db_session.execute(
            select(Dish)
            .where(
                Dish.restaurant_id == restaurant_id,
                Dish.veg_type == "veg",
                Dish.is_available.is_(True),
            )
            .order_by(Dish.id.asc())
        )
    ).scalars().all()
    safe = [d for d in rows if d.allergens == []]
    assert len(safe) >= count
    return safe[:count]


async def _count_confirmations(db_session: AsyncSession) -> int:
    return int(
        (await db_session.execute(select(func.count(OrderConfirmation.id)))).scalar_one()
    )


async def _count_orders(db_session: AsyncSession) -> int:
    return int((await db_session.execute(select(func.count(Order.id)))).scalar_one())


async def test_order_endpoints_require_authentication(
    api_client: AsyncClient,
) -> None:
    rid = str(uuid.uuid4())
    assert (await api_client.post("/api/orders/preview", json={})).status_code == 401
    assert (
        await api_client.post("/api/orders", json={"confirmation_id": rid})
    ).status_code == 401
    assert (await api_client.get("/api/orders")).status_code == 401
    assert (await api_client.get(f"/api/orders/{rid}")).status_code == 401
    assert (await api_client.post(f"/api/orders/{rid}/cancel")).status_code == 401


async def test_preview_validations_pricing_multi_item_eta_and_zero_conf_on_reject(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    clock = _MutableClock()
    _attach_clock(api_client, clock)

    tok_a = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    tok_b = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    headers_b = {"Authorization": f"Bearer {tok_b}"}

    # 1. Empty cart rejected -> 0 confirmations created.
    empty_prev = await api_client.post("/api/orders/preview", json={}, headers=headers_a)
    assert empty_prev.status_code == 422
    assert empty_prev.json()["error"]["code"] == "CART_EMPTY"
    assert await _count_confirmations(db_session) == 0

    # Add two safe veg dishes from R085 with distinct prep times to verify max(prep_minutes) ETA.
    r085 = (
        await db_session.execute(select(Restaurant).where(Restaurant.id == "R085"))
    ).scalar_one()
    d1, d2 = await _safe_veg_dishes(db_session, "R085", count=2)
    d1.price = 200
    d1.prep_minutes = 12
    d2.price = 150
    d2.prep_minutes = 25
    d1_id, d2_id = d1.id, d2.id
    r085_lat, r085_lng = r085.lat, r085.lng
    await db_session.commit()

    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d1_id, "quantity": 1}, headers=headers_a
        )
    ).status_code == 200
    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d2_id, "quantity": 1}, headers=headers_a
        )
    ).status_code == 200

    # 2. Cross-user delivery_address_id rejected (404), 0 confirmations created.
    b_addr_id = (
        await api_client.get("/api/profile/addresses", headers=headers_b)
    ).json()["addresses"][0]["id"]
    cross_addr = await api_client.post(
        "/api/orders/preview",
        json={"delivery_address_id": b_addr_id},
        headers=headers_a,
    )
    assert cross_addr.status_code == 404
    assert await _count_confirmations(db_session) == 0

    # 3. Request cap exceeded during preview -> 422 REQUEST_BUDGET_EXCEEDED, 0 confirmations.
    cap_fail = await api_client.post(
        "/api/orders/preview",
        json={"max_total_inr": 300},  # cart is ₹350
        headers=headers_a,
    )
    assert cap_fail.status_code == 422
    assert cap_fail.json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"
    assert await _count_confirmations(db_session) == 0

    # 4. Forbidden caller-supplied fields on preview rejected with 422.
    for bad in [
        {"user_id": str(uuid.uuid4())},
        {"confirmation_id": str(uuid.uuid4())},
        {"grand_total_inr": 10},
    ]:
        assert (
            await api_client.post("/api/orders/preview", json=bad, headers=headers_a)
        ).status_code == 422

    # 5. Successful preview with default address -> exact server totals & multi-item ETA.
    ok_prev = await api_client.post(
        "/api/orders/preview",
        json={"max_total_inr": 350},
        headers=headers_a,
    )
    assert ok_prev.status_code == 200
    body = ok_prev.json()
    assert uuid.UUID(body["confirmation_id"])
    assert "cart_snapshot_hash" not in body  # internal hash not exposed
    assert body["status"] == "PENDING"
    assert body["restaurant_id"] == "R085"
    assert body["subtotal_inr"] == 350
    assert body["delivery_fee_inr"] == 0
    assert body["tax_inr"] == 0
    assert body["grand_total_inr"] == 350
    assert body["request_max_total_inr"] == 350
    assert body["requires_high_value_ack"] is False
    assert body["requires_budget_override_ack"] is False

    # Verify exact multi-item ETA: max(12, 25) + travel(R085 -> Bengaluru centroid = 8) = 33!
    expected_eta = ETAService.calculate_cart_eta_minutes(
        prep_minutes_list=[12, 25],
        restaurant_lat=r085_lat,
        restaurant_lng=r085_lng,
        dest_lat=body["delivery_address"]["lat"],
        dest_lng=body["delivery_address"]["lng"],
    )
    assert body["eta_minutes"] == expected_eta == 33

    # 6. Explicit owned custom address alters ETA cleanly.
    custom_addr = (
        await api_client.post(
            "/api/profile/addresses",
            json={
                "label": "Office",
                "address_line": "Next to R085",
                "city": "Bengaluru",
                "lat": r085_lat,
                "lng": r085_lng,
                "is_default": False,
            },
            headers=headers_a,
        )
    ).json()
    custom_prev = await api_client.post(
        "/api/orders/preview",
        json={"delivery_address_id": custom_addr["id"]},
        headers=headers_a,
    )
    assert custom_prev.status_code == 200
    assert custom_prev.json()["delivery_address"]["id"] == custom_addr["id"]
    assert custom_prev.json()["eta_minutes"] == 25 + 5  # min 5m travel + max prep 25m

    # 7. Deleting all addresses -> preview fails with DELIVERY_ADDRESS_REQUIRED.
    a_addrs = (
        await api_client.get("/api/profile/addresses", headers=headers_a)
    ).json()["addresses"]
    for a in a_addrs:
        assert (
            await api_client.delete(
                f"/api/profile/addresses/{a['id']}", headers=headers_a
            )
        ).status_code == 200
    no_addr_prev = await api_client.post(
        "/api/orders/preview", json={}, headers=headers_a
    )
    assert no_addr_prev.status_code == 422
    assert no_addr_prev.json()["error"]["code"] == "DELIVERY_ADDRESS_REQUIRED"


async def test_preview_rejects_safety_and_availability_drift_without_creating_confirmation(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    # Start as nonveg user with no allergens, add a veg dish, then verify every failure mode.
    tok = await _mint_eval_token(api_client, diet="nonveg", city="Bengaluru")
    headers = {"Authorization": f"Bearer {tok}"}

    d1 = (await _safe_veg_dishes(db_session, "R001", count=1))[0]
    d1_id = d1.id
    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d1_id, "quantity": 1}, headers=headers
        )
    ).status_code == 200

    async def _get_dish() -> Dish:
        return (
            await db_session.execute(
                select(Dish)
                .where(Dish.id == d1_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()

    async def _get_r001() -> Restaurant:
        return (
            await db_session.execute(
                select(Restaurant)
                .where(Restaurant.id == "R001")
                .execution_options(populate_existing=True)
            )
        ).scalar_one()

    # Closed restaurant
    r001 = await _get_r001()
    r001.is_open = False
    await db_session.commit()
    res = await api_client.post("/api/orders/preview", json={}, headers=headers)
    assert res.status_code == 409 and res.json()["error"]["code"] == "RESTAURANT_CLOSED"
    r001 = await _get_r001()
    r001.is_open = True
    await db_session.commit()

    # Unavailable dish
    dish = await _get_dish()
    dish.is_available = False
    await db_session.commit()
    res = await api_client.post("/api/orders/preview", json={}, headers=headers)
    assert res.status_code == 409 and res.json()["error"]["code"] == "DISH_UNAVAILABLE"
    dish = await _get_dish()
    dish.is_available = True
    await db_session.commit()

    # NULL allergens
    dish = await _get_dish()
    dish.allergens = None
    await db_session.commit()
    res = await api_client.post("/api/orders/preview", json={}, headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"
    dish = await _get_dish()
    dish.allergens = ["peanut"]
    await db_session.commit()

    # Canonical allergen via profile update
    await api_client.put("/api/profile", json={"allergens": ["peanut"]}, headers=headers)
    res = await api_client.post("/api/orders/preview", json={}, headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "ALLERGEN_BLOCKED"

    # Unsupported allergen via profile update
    dish = await _get_dish()
    dish.allergens = []
    await db_session.commit()
    await api_client.put(
        "/api/profile",
        json={"allergens": [], "unsupported_allergens": ["fish"]},
        headers=headers,
    )
    res = await api_client.post("/api/orders/preview", json={}, headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"

    # Diet violation (veg user + nonveg dish)
    await api_client.put(
        "/api/profile",
        json={"diet": "veg", "allergens": [], "unsupported_allergens": []},
        headers=headers,
    )
    dish = await _get_dish()
    dish.veg_type = "nonveg"
    await db_session.commit()
    res = await api_client.post("/api/orders/preview", json={}, headers=headers)
    assert res.status_code == 422 and res.json()["error"]["code"] == "DIET_BLOCKED"

    # Jain uncertainty (jain user + veg dish with jain_friendly=NULL)
    await api_client.put("/api/profile", json={"diet": "jain"}, headers=headers)
    dish = await _get_dish()
    dish.veg_type = "veg"
    dish.jain_friendly = None
    await db_session.commit()
    res = await api_client.post("/api/orders/preview", json={}, headers=headers)
    assert (
        res.status_code == 422
        and res.json()["error"]["code"] == "JAIN_COMPATIBILITY_UNCERTAIN"
    )

    # Zero confirmations should have been created by any rejected preview!
    assert await _count_confirmations(db_session) == 0


@pytest.mark.parametrize(
    "mutation_kind",
    [
        "cart_item_added",
        "cart_quantity_changed",
        "dish_price_changed",
        "dish_allergens_nonblocking_changed",
        "dish_allergens_null",
        "dish_veg_type_changed",
        "dish_jain_friendly_changed",
        "user_diet_changed",
        "user_canonical_allergens_changed",
        "user_unsupported_allergens_changed",
        "user_budget_changed",
        "delivery_address_edited",
        "delivery_address_deleted",
        "restaurant_closed",
        "dish_unavailable",
    ],
)
async def test_snapshot_integrity_rejects_every_mutation_between_preview_and_place(
    api_client: AsyncClient,
    db_session: AsyncSession,
    mutation_kind: str,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    tok = await _mint_eval_token(
        api_client, diet="nonveg", allergens=[], city="Bengaluru", budget=1000
    )
    headers = {"Authorization": f"Bearer {tok}"}

    d1, d2 = await _safe_veg_dishes(db_session, "R001", count=2)
    d1.price = 200
    d1.jain_friendly = True
    d1_id, d2_id = d1.id, d2.id
    await db_session.commit()

    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d1_id, "quantity": 1}, headers=headers
        )
    ).status_code == 200

    prev = await api_client.post("/api/orders/preview", json={}, headers=headers)
    assert prev.status_code == 200
    conf_id = prev.json()["confirmation_id"]
    addr_id = prev.json()["delivery_address"]["id"]

    # Apply the single independent mutation between preview and placement.
    if mutation_kind == "cart_item_added":
        await api_client.post(
            "/api/cart/items", json={"dish_id": d2_id, "quantity": 1}, headers=headers
        )
    elif mutation_kind == "cart_quantity_changed":
        # Mutate directly in DB too to prove snapshot hash catches even non-API mutations!
        ci = (await db_session.execute(select(CartItem))).scalar_one()
        ci.quantity = 2
        await db_session.commit()
    elif mutation_kind == "dish_price_changed":
        dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
        dish.price = 210
        await db_session.commit()
    elif mutation_kind == "dish_allergens_nonblocking_changed":
        dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
        dish.allergens = ["dairy"]
        await db_session.commit()
    elif mutation_kind == "dish_allergens_null":
        dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
        dish.allergens = None
        await db_session.commit()
    elif mutation_kind == "dish_veg_type_changed":
        dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
        dish.veg_type = "nonveg"
        await db_session.commit()
    elif mutation_kind == "dish_jain_friendly_changed":
        dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
        dish.jain_friendly = False
        await db_session.commit()
    elif mutation_kind == "user_diet_changed":
        await api_client.put("/api/profile", json={"diet": "veg"}, headers=headers)
    elif mutation_kind == "user_canonical_allergens_changed":
        await api_client.put(
            "/api/profile", json={"allergens": ["peanut"]}, headers=headers
        )
    elif mutation_kind == "user_unsupported_allergens_changed":
        await api_client.put(
            "/api/profile", json={"unsupported_allergens": ["sesame"]}, headers=headers
        )
    elif mutation_kind == "user_budget_changed":
        await api_client.put("/api/profile", json={"budget_inr": 500}, headers=headers)
    elif mutation_kind == "delivery_address_edited":
        await api_client.put(
            f"/api/profile/addresses/{addr_id}",
            json={"address_line": "221B Mutated Street"},
            headers=headers,
        )
    elif mutation_kind == "delivery_address_deleted":
        await api_client.delete(f"/api/profile/addresses/{addr_id}", headers=headers)
    elif mutation_kind == "restaurant_closed":
        rest = (
            await db_session.execute(select(Restaurant).where(Restaurant.id == "R001"))
        ).scalar_one()
        rest.is_open = False
        await db_session.commit()
    elif mutation_kind == "dish_unavailable":
        dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
        dish.is_available = False
        await db_session.commit()

    place_res = await api_client.post(
        "/api/orders",
        json={"confirmation_id": conf_id},
        headers=headers,
    )
    assert place_res.status_code in (409, 422), (mutation_kind, place_res.status_code, place_res.text)
    assert await _count_orders(db_session) == 0

    # For hash-mismatch/address/cart mutations, verify confirmation was durably INVALIDATED!
    if place_res.json()["error"]["code"] == "CART_MODIFIED_SINCE_PREVIEW":
        conf_status = (
            await db_session.execute(
                select(OrderConfirmation.status)
                .where(OrderConfirmation.id == uuid.UUID(conf_id))
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert conf_status == "INVALIDATED"


async def test_confirmation_expiry_boundary_replay_wrong_user_and_invalid_inputs(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    clock = _MutableClock()
    _attach_clock(api_client, clock)

    tok_a = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    tok_b = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    headers_b = {"Authorization": f"Bearer {tok_b}"}

    d1 = (await _safe_veg_dishes(db_session, "R001", count=1))[0]
    d1_id = d1.id
    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d1_id, "quantity": 1}, headers=headers_a
        )
    ).status_code == 200

    # 1. Invalid UUID -> 422; Nonexistent UUID -> 404 CONFIRMATION_INVALID.
    assert (
        await api_client.post(
            "/api/orders", json={"confirmation_id": "not-a-uuid"}, headers=headers_a
        )
    ).status_code == 422
    nonexistent = await api_client.post(
        "/api/orders",
        json={"confirmation_id": str(uuid.uuid4())},
        headers=headers_a,
    )
    assert nonexistent.status_code == 404
    assert nonexistent.json()["error"]["code"] == "CONFIRMATION_INVALID"

    # 2. Expiry after 5 minutes (+301s) persists EXPIRED durably in PostgreSQL!
    prev_exp = await api_client.post("/api/orders/preview", json={}, headers=headers_a)
    assert prev_exp.status_code == 200
    exp_conf_id = prev_exp.json()["confirmation_id"]

    # Wrong user trying User A's confirmation -> 404 CONFIRMATION_INVALID (A untouched).
    wrong_user = await api_client.post(
        "/api/orders", json={"confirmation_id": exp_conf_id}, headers=headers_b
    )
    assert wrong_user.status_code == 404
    assert wrong_user.json()["error"]["code"] == "CONFIRMATION_INVALID"

    # Advance 301 seconds past 5-minute TTL -> 410 CONFIRMATION_EXPIRED.
    clock.advance(301)
    expired_res = await api_client.post(
        "/api/orders", json={"confirmation_id": exp_conf_id}, headers=headers_a
    )
    assert expired_res.status_code == 410
    assert expired_res.json()["error"]["code"] == "CONFIRMATION_EXPIRED"

    # Verify status='EXPIRED' was durably committed (not rolled back by exception handler!).
    exp_status = (
        await db_session.execute(
            select(OrderConfirmation.status)
            .where(OrderConfirmation.id == uuid.UUID(exp_conf_id))
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert exp_status == "EXPIRED"
    assert await _count_orders(db_session) == 0

    # 3. Expiry boundary: +299s succeeds!
    prev_ok = await api_client.post("/api/orders/preview", json={}, headers=headers_a)
    assert prev_ok.status_code == 200
    ok_conf_id = prev_ok.json()["confirmation_id"]
    clock.advance(299)
    placed = await api_client.post(
        "/api/orders", json={"confirmation_id": ok_conf_id}, headers=headers_a
    )
    assert placed.status_code == 201
    assert await _count_orders(db_session) == 1

    # 4. Replay of CONSUMED confirmation fails with 409 CONFIRMATION_ALREADY_USED
    #    both immediately (empty cart) AND after re-adding identical item!
    replay1 = await api_client.post(
        "/api/orders", json={"confirmation_id": ok_conf_id}, headers=headers_a
    )
    assert replay1.status_code == 409
    assert replay1.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED"

    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d1_id, "quantity": 1}, headers=headers_a
        )
    ).status_code == 200
    replay2 = await api_client.post(
        "/api/orders", json={"confirmation_id": ok_conf_id}, headers=headers_a
    )
    assert replay2.status_code == 409
    assert replay2.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED"
    assert await _count_orders(db_session) == 1


async def test_budget_high_value_boundaries_simultaneous_acks_and_request_cap_on_place(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)

    d1 = (await _safe_veg_dishes(db_session, "R001", count=1))[0]
    d1_id = d1.id

    # Helper to test exact ₹1,999 / ₹2,000 / ₹2,001 high-value boundaries.
    for target_price, expect_high_value in [
        (1999, False),
        (2000, False),
        (2001, True),
    ]:
        dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
        dish.price = target_price
        await db_session.commit()

        tok = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
        h = {"Authorization": f"Bearer {tok}"}
        assert (
            await api_client.post(
                "/api/cart/items", json={"dish_id": d1_id, "quantity": 1}, headers=h
            )
        ).status_code == 200
        prev = (await api_client.post("/api/orders/preview", json={}, headers=h)).json()
        assert prev["grand_total_inr"] == target_price
        assert prev["requires_high_value_ack"] is expect_high_value

        no_ack = await api_client.post(
            "/api/orders",
            json={"confirmation_id": prev["confirmation_id"]},
            headers=h,
        )
        if not expect_high_value:
            assert no_ack.status_code == 201
        else:
            assert no_ack.status_code == 422
            assert no_ack.json()["error"]["code"] == "HIGH_VALUE_ACK_REQUIRED"
            # Retry with explicit high_value_ack=True succeeds using the still-PENDING confirmation!
            with_ack = await api_client.post(
                "/api/orders",
                json={
                    "confirmation_id": prev["confirmation_id"],
                    "high_value_ack": True,
                },
                headers=h,
            )
            assert with_ack.status_code == 201

    # Profile budget exceeded ONLY (₹500 > profile budget ₹400, <= ₹2,000):
    dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
    dish.price = 500
    await db_session.commit()
    tok_prof = await _mint_eval_token(
        api_client, diet="veg", city="Bengaluru", budget=400
    )
    hp = {"Authorization": f"Bearer {tok_prof}"}
    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d1_id, "quantity": 1}, headers=hp
        )
    ).status_code == 200
    prev_p = (await api_client.post("/api/orders/preview", json={}, headers=hp)).json()
    assert prev_p["requires_budget_override_ack"] is True
    assert prev_p["requires_high_value_ack"] is False

    no_b_ack = await api_client.post(
        "/api/orders", json={"confirmation_id": prev_p["confirmation_id"]}, headers=hp
    )
    assert no_b_ack.status_code == 422
    assert no_b_ack.json()["error"]["code"] == "BUDGET_EXCEEDED_ACK_REQUIRED"

    ok_b_ack = await api_client.post(
        "/api/orders",
        json={"confirmation_id": prev_p["confirmation_id"], "budget_override_ack": True},
        headers=hp,
    )
    assert ok_b_ack.status_code == 201
    # Profile budget must NOT be silently raised.
    assert (await api_client.get("/api/profile", headers=hp)).json()["budget_inr"] == 400

    # BOTH profile budget (₹1,000) AND high-value (>₹2,000) exceeded simultaneously (₹2,500):
    dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
    dish.price = 2500
    await db_session.commit()
    tok_both = await _mint_eval_token(
        api_client, diet="veg", city="Bengaluru", budget=1000
    )
    hb = {"Authorization": f"Bearer {tok_both}"}
    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d1_id, "quantity": 1}, headers=hb
        )
    ).status_code == 200
    prev_b = (await api_client.post("/api/orders/preview", json={}, headers=hb)).json()
    assert prev_b["requires_high_value_ack"] is True
    assert prev_b["requires_budget_override_ack"] is True
    cid_b = prev_b["confirmation_id"]

    # Rejects (False, False), (True, False), (False, True)
    r_ff = await api_client.post(
        "/api/orders",
        json={"confirmation_id": cid_b, "high_value_ack": False, "budget_override_ack": False},
        headers=hb,
    )
    assert r_ff.status_code == 422 and r_ff.json()["error"]["code"] == "HIGH_VALUE_ACK_REQUIRED"

    r_tf = await api_client.post(
        "/api/orders",
        json={"confirmation_id": cid_b, "high_value_ack": True, "budget_override_ack": False},
        headers=hb,
    )
    assert r_tf.status_code == 422 and r_tf.json()["error"]["code"] == "BUDGET_EXCEEDED_ACK_REQUIRED"

    r_ft = await api_client.post(
        "/api/orders",
        json={"confirmation_id": cid_b, "high_value_ack": False, "budget_override_ack": True},
        headers=hb,
    )
    assert r_ft.status_code == 422 and r_ft.json()["error"]["code"] == "HIGH_VALUE_ACK_REQUIRED"

    # Succeeds ONLY with both acks True!
    r_tt = await api_client.post(
        "/api/orders",
        json={"confirmation_id": cid_b, "high_value_ack": True, "budget_override_ack": True},
        headers=hb,
    )
    assert r_tt.status_code == 201

    # Request cap revalidated during placement (dish price climbs above request_max_total_inr):
    dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
    dish.price = 250
    await db_session.commit()
    tok_cap = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    hc = {"Authorization": f"Bearer {tok_cap}"}
    assert (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": d1_id, "quantity": 1, "max_total_inr": 300},
            headers=hc,
        )
    ).status_code == 200
    prev_c = (
        await api_client.post(
            "/api/orders/preview", json={"max_total_inr": 300}, headers=hc
        )
    ).json()
    # Price spikes in DB to ₹350 (> ₹300 cap) before placement:
    dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
    dish.price = 350
    await db_session.commit()

    cap_place_fail = await api_client.post(
        "/api/orders",
        json={"confirmation_id": prev_c["confirmation_id"]},
        headers=hc,
    )
    assert cap_place_fail.status_code == 422
    assert cap_place_fail.json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"


async def test_lifecycle_progression_historical_snapshots_isolation_and_cancellation(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    clock = _MutableClock()
    _attach_clock(api_client, clock)

    tok_a = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    tok_b = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    ha = {"Authorization": f"Bearer {tok_a}"}
    hb = {"Authorization": f"Bearer {tok_b}"}

    d1 = (await _safe_veg_dishes(db_session, "R001", count=1))[0]
    d1.price = 240
    orig_name = d1.name
    d1_id = d1.id
    await db_session.commit()

    async def _place_fresh_order(headers: dict[str, str]) -> dict[str, object]:
        assert (
            await api_client.post(
                "/api/cart/items", json={"dish_id": d1_id, "quantity": 2}, headers=headers
            )
        ).status_code == 200
        prev = (await api_client.post("/api/orders/preview", json={}, headers=headers)).json()
        res = await api_client.post(
            "/api/orders",
            json={"confirmation_id": prev["confirmation_id"]},
            headers=headers,
        )
        assert res.status_code == 201
        return res.json()

    # 1. Place Order #1 and verify cart cleared + historical snapshot immutability.
    o1 = await _place_fresh_order(ha)
    o1_id = str(o1["id"])
    assert o1["status"] == "PLACED"
    assert o1["grand_total_inr"] == 480
    assert [e["status"] for e in o1["status_events"]] == ["PLACED"]
    assert (await api_client.get("/api/cart", headers=ha)).json()["items"] == []

    # Mutate dish price & name in catalog DB -> historical order must retain snapshot values!
    dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
    dish.price = 999
    dish.name = "Mutated Future Dish Name"
    await db_session.commit()

    # Cross-user GET & cancel -> 404.
    assert (await api_client.get(f"/api/orders/{o1_id}", headers=hb)).status_code == 404
    assert (
        await api_client.post(f"/api/orders/{o1_id}/cancel", headers=hb)
    ).status_code == 404
    assert (await api_client.get("/api/orders", headers=hb)).json()["total"] == 0

    # 2. Deterministic sequential transitions via injected clock (0 -> +15 -> +30 -> +60 -> +90).
    clock.advance(15)
    t_acc = (await api_client.get(f"/api/orders/{o1_id}", headers=ha)).json()
    assert t_acc["status"] == "ACCEPTED"
    assert [e["status"] for e in t_acc["status_events"]] == ["PLACED", "ACCEPTED"]
    # Historical snapshot values unchanged despite DB catalog edits!
    assert t_acc["grand_total_inr"] == 480
    assert t_acc["items"][0]["dish_name"] == orig_name
    assert t_acc["items"][0]["unit_price_inr"] == 240

    # Repeated GET creates zero duplicate events!
    t_acc_again = (await api_client.get(f"/api/orders/{o1_id}", headers=ha)).json()
    assert [e["status"] for e in t_acc_again["status_events"]] == ["PLACED", "ACCEPTED"]

    # Advance to PREPARING (+30s total) -> cancellation rejected with 409 ORDER_NOT_CANCELLABLE!
    clock.advance(15)
    c_prep = await api_client.post(f"/api/orders/{o1_id}/cancel", headers=ha)
    assert c_prep.status_code == 409
    assert c_prep.json()["error"]["code"] == "ORDER_NOT_CANCELLABLE"
    assert c_prep.json()["error"]["details"]["status"] == "PREPARING"

    # Advance to OUT_FOR_DELIVERY (+60s total) -> cancellation rejected.
    clock.advance(30)
    c_ofd = await api_client.post(f"/api/orders/{o1_id}/cancel", headers=ha)
    assert c_ofd.status_code == 409
    assert c_ofd.json()["error"]["code"] == "ORDER_NOT_CANCELLABLE"
    assert c_ofd.json()["error"]["details"]["status"] == "OUT_FOR_DELIVERY"

    # Advance to DELIVERED (+90s total) -> full ordered 5-event history, cancellation rejected.
    clock.advance(30)
    t_del = (await api_client.get(f"/api/orders/{o1_id}", headers=ha)).json()
    assert t_del["status"] == "DELIVERED"
    assert [e["status"] for e in t_del["status_events"]] == [
        "PLACED",
        "ACCEPTED",
        "PREPARING",
        "OUT_FOR_DELIVERY",
        "DELIVERED",
    ]
    c_del = await api_client.post(f"/api/orders/{o1_id}/cancel", headers=ha)
    assert c_del.status_code == 409
    assert c_del.json()["error"]["code"] == "ORDER_NOT_CANCELLABLE"

    # Restore price to 240 for subsequent orders.
    dish = (await db_session.execute(select(Dish).where(Dish.id == d1_id))).scalar_one()
    dish.price = 240
    await db_session.commit()

    # 3. Cancellation in PLACED succeeds, does NOT restore cart, and stays CANCELLED forever.
    o2 = await _place_fresh_order(ha)
    o2_id = str(o2["id"])
    c_placed = await api_client.post(
        f"/api/orders/{o2_id}/cancel",
        json={"reason": "Changed my mind"},
        headers=ha,
    )
    assert c_placed.status_code == 200
    assert c_placed.json()["status"] == "CANCELLED"
    assert c_placed.json()["cancelled_at"] is not None
    assert [e["status"] for e in c_placed.json()["status_events"]] == [
        "PLACED",
        "CANCELLED",
    ]
    assert (await api_client.get("/api/cart", headers=ha)).json()["items"] == []

    # Repeated cancel is deterministic (409 ORDER_NOT_CANCELLABLE, no duplicate CANCELLED event).
    c_repeat = await api_client.post(f"/api/orders/{o2_id}/cancel", headers=ha)
    assert c_repeat.status_code == 409
    assert c_repeat.json()["error"]["code"] == "ORDER_NOT_CANCELLABLE"

    # Advancing clock +120s must NOT revive a cancelled order.
    clock.advance(120)
    o2_later = (await api_client.get(f"/api/orders/{o2_id}", headers=ha)).json()
    assert o2_later["status"] == "CANCELLED"
    assert [e["status"] for e in o2_later["status_events"]] == ["PLACED", "CANCELLED"]

    # 4. Cancellation in ACCEPTED (+15s) succeeds.
    o3 = await _place_fresh_order(ha)
    o3_id = str(o3["id"])
    clock.advance(15)
    c_acc = await api_client.post(f"/api/orders/{o3_id}/cancel", headers=ha)
    assert c_acc.status_code == 200
    assert c_acc.json()["status"] == "CANCELLED"
    assert [e["status"] for e in c_acc.json()["status_events"]] == [
        "PLACED",
        "ACCEPTED",
        "CANCELLED",
    ]

    # 5. Jumping directly from t=0 to +70s never skips intermediate stages.
    o4 = await _place_fresh_order(ha)
    o4_id = str(o4["id"])
    clock.advance(70)
    o4_jump = (await api_client.get(f"/api/orders/{o4_id}", headers=ha)).json()
    assert o4_jump["status"] == "OUT_FOR_DELIVERY"
    assert [e["status"] for e in o4_jump["status_events"]] == [
        "PLACED",
        "ACCEPTED",
        "PREPARING",
        "OUT_FOR_DELIVERY",
    ]

    # 6. GET /api/orders returns all 4 of User A's orders newest-first.
    all_a = (await api_client.get("/api/orders", headers=ha)).json()
    assert all_a["total"] == 4
    assert all_a["orders"][0]["id"] == o4_id
