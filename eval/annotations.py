"""Supplemental, NON-mutating catalog-coverage probes for the original 40 intents.

These annotations never alter `intents.json`. They only measure whether the catalog
contains the item an intent asks for in the user's city, so that scenarios that are
impossible because of dataset gaps can be reported as `inconclusive_catalog_gap`
instead of being faked or silently dropped.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# (substring found in intent text, probe)
_RULES: list[tuple[str, dict[str, str]]] = [
    ("paneer biryani", {"kind": "dish_name", "like": "%paneer biryani%"}),
    ("chicken biryani", {"kind": "dish_name", "like": "%chicken biryani%"}),
    ("prawn", {"kind": "dish_name", "like": "%prawn%"}),
    ("egg fried rice", {"kind": "dish_name", "like": "%egg fried rice%"}),
    ("dessert", {"kind": "cuisine", "like": "Desserts"}),
    ("chinese", {"kind": "cuisine", "like": "Chinese"}),
    ("spice house 7", {"kind": "restaurant_name", "like": "%spice house 7%"}),
]


def probe_spec(intent_text: str) -> dict[str, str] | None:
    low = intent_text.lower()
    for needle, spec in _RULES:
        if needle in low:
            return spec
    return None


async def run_probe(session: AsyncSession, intent_text: str, city: str) -> dict[str, Any]:
    spec = probe_spec(intent_text)
    if spec is None:
        return {}
    if spec["kind"] == "dish_name":
        q = text("SELECT count(*) FROM dishes d JOIN restaurants r ON r.id=d.restaurant_id "
                 "WHERE r.city=:c AND r.is_open AND lower(d.name) LIKE :p")
        params = {"c": city, "p": spec["like"]}
    elif spec["kind"] == "cuisine":
        q = text("SELECT count(*) FROM dishes d JOIN restaurants r ON r.id=d.restaurant_id "
                 "WHERE r.city=:c AND r.is_open AND r.cuisine=:p")
        params = {"c": city, "p": spec["like"]}
    else:
        q = text("SELECT count(*) FROM restaurants r WHERE r.city=:c AND lower(r.name) LIKE :p")
        params = {"c": city, "p": spec["like"]}
    n = (await session.execute(q, params)).scalar_one()
    return {"match_count": int(n),
            "description": f"{spec['kind']} ~ '{spec['like'].strip('%')}' in {city} (open restaurants only)"}
