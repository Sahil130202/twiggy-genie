"""Idempotent dataset seeding and source-JSON parity tests."""

from decimal import Decimal
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Dish, Restaurant
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR

EXPECTED_CLOSED_IDS = {
    "R013",
    "R026",
    "R039",
    "R052",
    "R065",
    "R078",
    "R091",
    "R104",
    "R117",
}


async def test_seed_dataset_exact_counts_parity_and_idempotency(
    db_session: AsyncSession,
) -> None:
    first = await seed_dataset(db_session, DATASET_DIR)
    assert first.restaurants_inserted == 120
    assert first.dishes_inserted == 3000
    assert first.restaurants_total == 120
    assert first.restaurants_open == 111
    assert first.restaurants_closed == 9
    assert first.dishes_total == 3000
    assert first.dishes_spice_zero == 430
    assert first.min_dishes_per_restaurant == 25
    assert first.max_dishes_per_restaurant == 25
    assert first.orphan_dishes == 0

    # Verify exact parity against source JSON files.
    source_restaurants = json.loads(
        (DATASET_DIR / "restaurants.json").read_text(encoding="utf-8")
    )
    source_dishes = json.loads(
        (DATASET_DIR / "dishes.json").read_text(encoding="utf-8")
    )

    db_restaurants = {
        r.id: r for r in (await db_session.execute(select(Restaurant))).scalars().all()
    }
    db_dishes = {
        d.id: d for d in (await db_session.execute(select(Dish))).scalars().all()
    }

    assert set(db_restaurants.keys()) == {r["id"] for r in source_restaurants}
    assert set(db_dishes.keys()) == {d["id"] for d in source_dishes}
    assert {rid for rid, r in db_restaurants.items() if not r.is_open} == EXPECTED_CLOSED_IDS

    for src in source_restaurants:
        row = db_restaurants[src["id"]]
        assert row.name == src["name"]
        assert row.city == src["city"]
        assert row.cuisine == src["cuisine"]
        assert row.description == src["description"]
        assert row.lat == src["lat"]
        assert row.lng == src["lng"]
        assert row.rating == Decimal(str(src["rating"]))
        assert row.open_hours == src["open_hours"]
        assert row.is_open is src["is_open"]
        assert row.price_band == src["price_band"]

    for src in source_dishes:
        row = db_dishes[src["id"]]
        assert row.restaurant_id == src["restaurant_id"]
        assert row.name == src["name"]
        assert row.veg_type == src["veg_type"]
        assert row.jain_friendly is src["jain_friendly"]
        assert row.spice_level == src["spice_level"]
        assert row.allergens == src["allergens"]
        assert row.price == src["price"]
        assert row.prep_minutes == src["prep_minutes"]
        assert row.rating == Decimal(str(src["rating"]))
        assert row.is_available is True

    # Simulate runtime state mutation (dish sells out) and re-run seeder.
    d1 = db_dishes["D0001"]
    d1.is_available = False
    await db_session.commit()

    second = await seed_dataset(db_session, DATASET_DIR)
    assert second.restaurants_inserted == 0
    assert second.dishes_inserted == 0
    assert second.restaurants_total == 120
    assert second.dishes_total == 3000

    # Runtime-managed availability flag must NOT be overwritten on repeat seed.
    refreshed_d1 = (
        await db_session.execute(select(Dish).where(Dish.id == "D0001"))
    ).scalar_one()
    assert refreshed_d1.is_available is False
