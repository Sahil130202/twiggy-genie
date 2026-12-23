"""Real PostgreSQL 16 concurrency tests for 10-way order placement, tracking & cancellation."""

import asyncio
from datetime import datetime, timedelta, timezone
import uuid

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.cart import CartItem
from app.models.catalog import Dish
from app.models.order import Order, OrderConfirmation, OrderStatusEvent
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR


class _MutableClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 23, 14, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


def _attach_clock(api_client: AsyncClient, clock: _MutableClock) -> None:
    api_client._transport.app.state.clock = clock  # type: ignore[attr-defined]


async def _mint_eval_token(api_client: AsyncClient) -> str:
    resp = await api_client.post(
        "/api/eval/token",
        json={"diet": "veg", "allergens": [], "city": "Bengaluru"},
    )
    assert resp.status_code == 200
    return str(resp.json()["token"])


async def _first_safe_veg_dish_id(db_session: AsyncSession) -> str:
    rows = (
        await db_session.execute(
            select(Dish)
            .where(
                Dish.restaurant_id == "R001",
                Dish.veg_type == "veg",
                Dish.is_available.is_(True),
            )
            .order_by(Dish.id.asc())
        )
    ).scalars().all()
    safe = [d for d in rows if d.allergens == []]
    assert safe
    return safe[0].id


async def test_ten_way_concurrent_order_placement_produces_exactly_one_order(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client)
    headers = {"Authorization": f"Bearer {token}"}
    dish_id = await _first_safe_veg_dish_id(db_session)

    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": dish_id, "quantity": 2}, headers=headers
        )
    ).status_code == 200
    prev = await api_client.post("/api/orders/preview", json={}, headers=headers)
    assert prev.status_code == 200
    confirmation_id = prev.json()["confirmation_id"]

    # Fire 10 simultaneous place_order requests for the exact same confirmation_id!
    responses = await asyncio.gather(
        *[
            api_client.post(
                "/api/orders",
                json={"confirmation_id": confirmation_id},
                headers=headers,
            )
            for _ in range(10)
        ]
    )

    created = [r for r in responses if r.status_code == 201]
    rejected = [r for r in responses if r.status_code == 409]
    server_errors = [r for r in responses if r.status_code >= 500]

    assert len(server_errors) == 0, [(r.status_code, r.text) for r in responses]
    assert len(created) == 1, [(r.status_code, r.text) for r in responses]
    assert len(rejected) == 9, [(r.status_code, r.text) for r in responses]
    assert all(
        r.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED" for r in rejected
    )

    # Verify authoritative PostgreSQL state directly:
    order_count = (await db_session.execute(select(func.count(Order.id)))).scalar_one()
    consumed_count = (
        await db_session.execute(
            select(func.count(OrderConfirmation.id)).where(
                OrderConfirmation.status == "CONSUMED"
            )
        )
    ).scalar_one()
    remaining_cart_items = (
        await db_session.execute(select(func.count(CartItem.id)))
    ).scalar_one()
    events = (
        await db_session.execute(select(OrderStatusEvent))
    ).scalars().all()

    assert order_count == 1
    assert consumed_count == 1
    assert remaining_cart_items == 0
    assert len(events) == 1
    assert events[0].status == "PLACED"


async def test_concurrent_tracking_produces_zero_duplicate_lifecycle_events(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    clock = _MutableClock()
    _attach_clock(api_client, clock)

    token = await _mint_eval_token(api_client)
    headers = {"Authorization": f"Bearer {token}"}
    dish_id = await _first_safe_veg_dish_id(db_session)

    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": dish_id, "quantity": 1}, headers=headers
        )
    ).status_code == 200
    cid = (await api_client.post("/api/orders/preview", json={}, headers=headers)).json()[
        "confirmation_id"
    ]
    order_id = (
        await api_client.post(
            "/api/orders", json={"confirmation_id": cid}, headers=headers
        )
    ).json()["id"]

    # Jump clock past DELIVERED (+95s) and fire 8 simultaneous tracking requests!
    clock.advance(95)
    responses = await asyncio.gather(
        *[
            api_client.get(f"/api/orders/{order_id}", headers=headers)
            for _ in range(8)
        ]
    )
    assert all(r.status_code == 200 for r in responses)
    for r in responses:
        body = r.json()
        assert body["status"] == "DELIVERED"
        assert [e["status"] for e in body["status_events"]] == [
            "PLACED",
            "ACCEPTED",
            "PREPARING",
            "OUT_FOR_DELIVERY",
            "DELIVERED",
        ]

    # Verify DB has strictly 5 unique status event rows for this order.
    event_count = (
        await db_session.execute(
            select(func.count(OrderStatusEvent.id)).where(
                OrderStatusEvent.order_id == uuid.UUID(order_id)
            )
        )
    ).scalar_one()
    assert event_count == 5


async def test_concurrent_cancel_and_lifecycle_advancement_stay_consistent(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    clock = _MutableClock()
    _attach_clock(api_client, clock)

    token = await _mint_eval_token(api_client)
    headers = {"Authorization": f"Bearer {token}"}
    dish_id = await _first_safe_veg_dish_id(db_session)

    # Scenario A: Race 3 cancels + 3 tracks at t=+15s (ACCEPTED, inside cancel window).
    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": dish_id, "quantity": 1}, headers=headers
        )
    ).status_code == 200
    cid_a = (
        await api_client.post("/api/orders/preview", json={}, headers=headers)
    ).json()["confirmation_id"]
    oid_a = (
        await api_client.post(
            "/api/orders", json={"confirmation_id": cid_a}, headers=headers
        )
    ).json()["id"]

    clock.advance(15)
    cancel_a = [
        api_client.post(f"/api/orders/{oid_a}/cancel", headers=headers)
        for _ in range(3)
    ]
    track_a = [
        api_client.get(f"/api/orders/{oid_a}", headers=headers) for _ in range(3)
    ]
    results_a = await asyncio.gather(*cancel_a, *track_a)
    cancel_res_a = results_a[:3]
    track_res_a = results_a[3:]

    assert sum(1 for r in cancel_res_a if r.status_code == 200) == 1
    assert sum(1 for r in cancel_res_a if r.status_code == 409) == 2
    assert all(r.status_code == 200 for r in track_res_a)

    final_a = (await api_client.get(f"/api/orders/{oid_a}", headers=headers)).json()
    assert final_a["status"] == "CANCELLED"
    assert [e["status"] for e in final_a["status_events"]] == [
        "PLACED",
        "ACCEPTED",
        "CANCELLED",
    ]

    # Scenario B: Race 3 cancels + 3 tracks at t=+35s (PREPARING, outside cancel window).
    assert (
        await api_client.post(
            "/api/cart/items", json={"dish_id": dish_id, "quantity": 1}, headers=headers
        )
    ).status_code == 200
    cid_b = (
        await api_client.post("/api/orders/preview", json={}, headers=headers)
    ).json()["confirmation_id"]
    oid_b = (
        await api_client.post(
            "/api/orders", json={"confirmation_id": cid_b}, headers=headers
        )
    ).json()["id"]

    clock.advance(35)
    cancel_b = [
        api_client.post(f"/api/orders/{oid_b}/cancel", headers=headers)
        for _ in range(3)
    ]
    track_b = [
        api_client.get(f"/api/orders/{oid_b}", headers=headers) for _ in range(3)
    ]
    results_b = await asyncio.gather(*cancel_b, *track_b)
    cancel_res_b = results_b[:3]
    track_res_b = results_b[3:]

    assert all(r.status_code == 409 for r in cancel_res_b)
    assert all(
        r.json()["error"]["code"] == "ORDER_NOT_CANCELLABLE" for r in cancel_res_b
    )
    assert all(r.status_code == 200 for r in track_res_b)

    final_b = (await api_client.get(f"/api/orders/{oid_b}", headers=headers)).json()
    assert final_b["status"] == "PREPARING"
    assert [e["status"] for e in final_b["status_events"]] == [
        "PLACED",
        "ACCEPTED",
        "PREPARING",
    ]
