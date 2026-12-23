"""Real PostgreSQL 16 concurrency tests for Phase 3B cart transactions & row locking."""

import asyncio

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.cart import Cart, CartItem
from app.models.catalog import Dish
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR


async def _mint_eval_token(
    api_client: AsyncClient,
    *,
    diet: str = "veg",
    city: str = "Bengaluru",
) -> str:
    resp = await api_client.post(
        "/api/eval/token",
        json={"diet": diet, "allergens": [], "city": city},
    )
    assert resp.status_code == 200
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


async def test_concurrent_same_dish_additions_no_duplicates_and_exact_sum(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client)
    headers = {"Authorization": f"Bearer {token}"}
    dish = (await _safe_veg_dishes(db_session, "R001", count=1))[0]

    # Fire 5 simultaneous additions of the same dish against a brand-new user with NO cart row yet.
    responses = await asyncio.gather(
        *[
            api_client.post(
                "/api/cart/items",
                json={"dish_id": dish.id, "quantity": 1},
                headers=headers,
            )
            for _ in range(5)
        ]
    )
    assert all(r.status_code == 200 for r in responses), [
        (r.status_code, r.text) for r in responses
    ]

    final_cart = (await api_client.get("/api/cart", headers=headers)).json()
    assert final_cart["item_count"] == 1
    assert final_cart["items"][0]["dish_id"] == dish.id
    assert final_cart["items"][0]["quantity"] == 5
    assert final_cart["grand_total_inr"] == dish.price * 5

    # Verify DB directly: strictly 1 cart row and strictly 1 cart_items row.
    db_session.expire_all()
    cart_count = (await db_session.execute(select(func.count(Cart.id)))).scalar_one()
    item_count = (await db_session.execute(select(func.count(CartItem.id)))).scalar_one()
    assert cart_count == 1
    assert item_count == 1


async def test_concurrent_quantity_updates_remain_consistent(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client)
    headers = {"Authorization": f"Bearer {token}"}
    dish = (await _safe_veg_dishes(db_session, "R001", count=1))[0]

    init = await api_client.post(
        "/api/cart/items", json={"dish_id": dish.id, "quantity": 1}, headers=headers
    )
    assert init.status_code == 200

    target_quantities = [2, 3, 4, 5, 6]
    responses = await asyncio.gather(
        *[
            api_client.patch(
                f"/api/cart/items/{dish.id}",
                json={"quantity": qty},
                headers=headers,
            )
            for qty in target_quantities
        ]
    )
    assert all(r.status_code == 200 for r in responses), [
        (r.status_code, r.text) for r in responses
    ]

    final_cart = (await api_client.get("/api/cart", headers=headers)).json()
    assert final_cart["item_count"] == 1
    final_qty = final_cart["items"][0]["quantity"]
    assert final_qty in target_quantities
    assert final_cart["grand_total_inr"] == dish.price * final_qty


async def test_concurrent_cart_replacements_preserve_single_restaurant_invariant(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client)
    headers = {"Authorization": f"Bearer {token}"}
    dish_r001 = (await _safe_veg_dishes(db_session, "R001", count=1))[0]
    dish_r085 = (await _safe_veg_dishes(db_session, "R085", count=1))[0]

    # Seed initial cart with R001.
    assert (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": dish_r001.id, "quantity": 2},
            headers=headers,
        )
    ).status_code == 200

    # Fire interleaved concurrent replace_cart=true requests for R001 and R085.
    responses = await asyncio.gather(
        api_client.post(
            "/api/cart/items",
            json={"dish_id": dish_r085.id, "quantity": 1, "replace_cart": True},
            headers=headers,
        ),
        api_client.post(
            "/api/cart/items",
            json={"dish_id": dish_r001.id, "quantity": 3, "replace_cart": True},
            headers=headers,
        ),
        api_client.post(
            "/api/cart/items",
            json={"dish_id": dish_r085.id, "quantity": 2, "replace_cart": True},
            headers=headers,
        ),
        api_client.post(
            "/api/cart/items",
            json={"dish_id": dish_r001.id, "quantity": 1, "replace_cart": True},
            headers=headers,
        ),
    )
    assert all(r.status_code == 200 for r in responses), [
        (r.status_code, r.text) for r in responses
    ]

    final_cart = (await api_client.get("/api/cart", headers=headers)).json()
    assert final_cart["item_count"] == 1
    assert final_cart["restaurant_id"] in {"R001", "R085"}
    sole_item = final_cart["items"][0]
    if final_cart["restaurant_id"] == "R001":
        assert sole_item["dish_id"] == dish_r001.id
    else:
        assert sole_item["dish_id"] == dish_r085.id


async def test_concurrent_removal_and_addition_stay_consistent(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client)
    headers = {"Authorization": f"Bearer {token}"}
    d1, d2 = await _safe_veg_dishes(db_session, "R001", count=2)

    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": d1.id, "quantity": 1}, headers=headers
        )
    ).status_code == 200

    # Concurrently remove d1 while adding d2 (same restaurant) and adding d1 again.
    r_del, r_add_d2, r_add_d1 = await asyncio.gather(
        api_client.delete(f"/api/cart/items/{d1.id}", headers=headers),
        api_client.post(
            "/api/cart/items", json={"dish_id": d2.id, "quantity": 1}, headers=headers
        ),
        api_client.post(
            "/api/cart/items", json={"dish_id": d1.id, "quantity": 1}, headers=headers
        ),
    )
    assert r_del.status_code == 200
    assert r_add_d2.status_code == 200
    assert r_add_d1.status_code == 200

    final_cart = (await api_client.get("/api/cart", headers=headers)).json()
    assert final_cart["restaurant_id"] == "R001"
    by_dish = {i["dish_id"]: i["quantity"] for i in final_cart["items"]}
    assert by_dish[d2.id] == 1
    # Depending on serialization order:
    # - del -> add_d1 => d1 qty == 1
    # - add_d1 -> del => d1 removed (not in by_dish)
    assert by_dish.get(d1.id) in (None, 1)


async def test_request_cap_enforced_strictly_under_concurrent_mutations(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client)
    headers = {"Authorization": f"Bearer {token}"}
    dish = (await _safe_veg_dishes(db_session, "R001", count=1))[0]
    dish.price = 200
    await db_session.commit()

    # Fire 5 simultaneous ₹200 additions with max_total_inr=300:
    # Strictly ONE must succeed (₹200 <= ₹300) and FOUR must fail with REQUEST_BUDGET_EXCEEDED!
    responses = await asyncio.gather(
        *[
            api_client.post(
                "/api/cart/items",
                json={"dish_id": dish.id, "quantity": 1, "max_total_inr": 300},
                headers=headers,
            )
            for _ in range(5)
        ]
    )
    ok_responses = [r for r in responses if r.status_code == 200]
    rejected_responses = [r for r in responses if r.status_code == 422]
    assert len(ok_responses) == 1, [(r.status_code, r.text) for r in responses]
    assert len(rejected_responses) == 4
    assert all(
        r.json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"
        for r in rejected_responses
    )

    final_cart = (await api_client.get("/api/cart", headers=headers)).json()
    assert final_cart["item_count"] == 1
    assert final_cart["items"][0]["quantity"] == 1
    assert final_cart["grand_total_inr"] == 200

    # Also test concurrent PATCHes racing against max_total_inr=300:
    # qty=2 (₹400) must ALWAYS fail; qty=1 (₹200) succeeds; DB total NEVER exceeds ₹300.
    patch_responses = await asyncio.gather(
        api_client.patch(
            f"/api/cart/items/{dish.id}",
            json={"quantity": 2, "max_total_inr": 300},
            headers=headers,
        ),
        api_client.patch(
            f"/api/cart/items/{dish.id}",
            json={"quantity": 1, "max_total_inr": 300},
            headers=headers,
        ),
        api_client.patch(
            f"/api/cart/items/{dish.id}",
            json={"quantity": 3, "max_total_inr": 300},
            headers=headers,
        ),
    )
    assert patch_responses[0].status_code == 422
    assert patch_responses[0].json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"
    assert patch_responses[1].status_code == 200
    assert patch_responses[2].status_code == 422
    assert patch_responses[2].json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"

    after_patch = (await api_client.get("/api/cart", headers=headers)).json()
    assert after_patch["grand_total_inr"] == 200
