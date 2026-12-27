"""Idempotent dataset seeder for Twiggy Genie (data/twiggy_genie_v1/*.json).

Usage:
    python -m app.seed.load_dataset
    python -m app.seed.load_dataset --dataset-dir ../data/twiggy_genie_v1
"""

import argparse
import asyncio
from dataclasses import asdict, dataclass
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.db import build_session_factory, normalize_asyncpg_url
from app.models.catalog import Dish, Restaurant


@dataclass(frozen=True)
class SeedSummary:
    """Verified database counts and insert telemetry after seeding."""

    restaurants_inserted: int
    dishes_inserted: int
    restaurants_total: int
    restaurants_open: int
    restaurants_closed: int
    dishes_total: int
    dishes_spice_zero: int
    min_dishes_per_restaurant: int
    max_dishes_per_restaurant: int
    orphan_dishes: int


def _load_json_array(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise FileNotFoundError(f"Required dataset file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError(f"Expected JSON array in {path}")
    return data


async def seed_dataset(session: AsyncSession, dataset_dir: Path) -> SeedSummary:
    """Load restaurants.json and dishes.json idempotently without touching runtime state.

    Uses PostgreSQL ON CONFLICT (id) DO NOTHING so:
    - Exact dataset IDs (R001-R120, D0001-D3000) and duplicate dish names are preserved.
    - Repeating the seeder never creates duplicates and never resets runtime-managed
      fields such as dishes.is_available or restaurants.is_open.
    """
    restaurants_raw = _load_json_array(dataset_dir / "restaurants.json")
    dishes_raw = _load_json_array(dataset_dir / "dishes.json")
    if not restaurants_raw or not dishes_raw:
        raise ValueError("Dataset JSON arrays must not be empty.")

    restaurant_rows = [
        {
            "id": str(r["id"]),
            "name": str(r["name"]),
            "city": str(r["city"]),
            "cuisine": str(r["cuisine"]),
            "description": str(r["description"]),
            "lat": float(r["lat"]),
            "lng": float(r["lng"]),
            "rating": Decimal(str(r["rating"])),
            "open_hours": str(r["open_hours"]),
            "is_open": bool(r["is_open"]),
            "price_band": int(r["price_band"]),
        }
        for r in restaurants_raw
    ]

    dish_rows = [
        {
            "id": str(d["id"]),
            "restaurant_id": str(d["restaurant_id"]),
            "name": str(d["name"]),
            "veg_type": str(d["veg_type"]),
            "jain_friendly": bool(d["jain_friendly"]),
            "spice_level": int(d["spice_level"]),
            "allergens": [str(a) for a in d["allergens"]],
            "price": int(d["price"]),
            "prep_minutes": int(d["prep_minutes"]),
            "rating": Decimal(str(d["rating"])),
            "is_available": True,
        }
        for d in dishes_raw
    ]

    try:
        rest_stmt = (
            pg_insert(Restaurant)
            .values(restaurant_rows)
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(Restaurant.id)
        )
        rest_result = await session.execute(rest_stmt)
        restaurants_inserted = len(rest_result.scalars().all())

        # Insert dishes in batches to remain well under PostgreSQL's 32,767 bind-parameter limit.
        dishes_inserted = 0
        batch_size = 500
        for start in range(0, len(dish_rows), batch_size):
            batch = dish_rows[start : start + batch_size]
            dish_stmt = (
                pg_insert(Dish)
                .values(batch)
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(Dish.id)
            )
            dish_result = await session.execute(dish_stmt)
            dishes_inserted += len(dish_result.scalars().all())

        await session.commit()
    except Exception:
        await session.rollback()
        raise

    restaurants_total = (await session.execute(select(func.count(Restaurant.id)))).scalar_one()
    restaurants_open = (
        await session.execute(select(func.count(Restaurant.id)).where(Restaurant.is_open.is_(True)))
    ).scalar_one()
    restaurants_closed = (
        await session.execute(
            select(func.count(Restaurant.id)).where(Restaurant.is_open.is_(False))
        )
    ).scalar_one()
    dishes_total = (await session.execute(select(func.count(Dish.id)))).scalar_one()
    dishes_spice_zero = (
        await session.execute(select(func.count(Dish.id)).where(Dish.spice_level == 0))
    ).scalar_one()

    per_rest_counts = (
        await session.execute(
            select(func.count(Dish.id))
            .select_from(Restaurant)
            .outerjoin(Dish, Dish.restaurant_id == Restaurant.id)
            .group_by(Restaurant.id)
        )
    ).scalars().all()
    min_per_rest = min(per_rest_counts) if per_rest_counts else 0
    max_per_rest = max(per_rest_counts) if per_rest_counts else 0

    orphan_dishes = (
        await session.execute(
            select(func.count(Dish.id))
            .outerjoin(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(Restaurant.id.is_(None))
        )
    ).scalar_one()

    return SeedSummary(
        restaurants_inserted=restaurants_inserted,
        dishes_inserted=dishes_inserted,
        restaurants_total=restaurants_total,
        restaurants_open=restaurants_open,
        restaurants_closed=restaurants_closed,
        dishes_total=dishes_total,
        dishes_spice_zero=dishes_spice_zero,
        min_dishes_per_restaurant=min_per_rest,
        max_dishes_per_restaurant=max_per_rest,
        orphan_dishes=orphan_dishes,
    )


async def _run_cli(database_url: str, dataset_dir: Path) -> SeedSummary:
    engine = create_async_engine(normalize_asyncpg_url(database_url), poolclass=NullPool)
    session_factory = build_session_factory(engine)
    try:
        async with session_factory() as session:
            return await seed_dataset(session, dataset_dir)
    finally:
        await engine.dispose()


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Seed Twiggy Genie catalog idempotently.")
    parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=settings.dataset_path,
        help="Directory containing restaurants.json and dishes.json.",
    )
    parser.add_argument(
        "--database-url",
        type=str,
        default=settings.database_url,
        help="Async SQLAlchemy PostgreSQL URL.",
    )
    args = parser.parse_args()

    summary = asyncio.run(_run_cli(args.database_url, args.dataset_dir.resolve()))
    print(json.dumps(asdict(summary), indent=2))


if __name__ == "__main__":
    main()
