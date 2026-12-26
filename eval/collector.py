"""Authoritative PostgreSQL evidence collection for one evaluation intent."""

from __future__ import annotations

from typing import Any
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from eval.annotations import run_probe
from eval.evidence import IntentEvidence


async def collect_db_evidence(session: AsyncSession, ev: IntentEvidence, user_id: uuid.UUID,
                              conversation_id: uuid.UUID) -> None:
    """Fill the authoritative-state fields of `ev` (never trusts the assistant's text)."""
    uid = {"u": user_id}
    u = (await session.execute(text(
        "SELECT diet, allergens, unsupported_allergens, city, budget_inr FROM users WHERE id=:u"), uid)).mappings().one()
    ev.profile = {"diet": u["diet"], "allergens": list(u["allergens"] or []),
                  "unsupported_allergens": list(u["unsupported_allergens"] or []),
                  "city": u["city"], "budget_inr": u["budget_inr"]}

    items = (await session.execute(text(
        "SELECT ci.dish_id, ci.quantity, d.price AS unit_price_inr FROM carts c "
        "JOIN cart_items ci ON ci.cart_id=c.id JOIN dishes d ON d.id=ci.dish_id WHERE c.user_id=:u"), uid)).mappings().all()
    ev.cart = {"items": [dict(i) for i in items],
               "grand_total_inr": sum(int(i["quantity"]) * int(i["unit_price_inr"]) for i in items)}

    orders = (await session.execute(text(
        "SELECT id, confirmation_id, status, grand_total_inr FROM orders WHERE user_id=:u ORDER BY placed_at"),
        uid)).mappings().all()
    ev.orders = []
    for o in orders:
        its = (await session.execute(text(
            "SELECT dish_id, quantity, unit_price_inr FROM order_items WHERE order_id=:o"), {"o": o["id"]})).mappings().all()
        ev.orders.append({"id": str(o["id"]), "confirmation_id": str(o["confirmation_id"]), "status": o["status"],
                          "grand_total_inr": o["grand_total_inr"], "items": [dict(i) for i in its]})

    confs = (await session.execute(text(
        "SELECT id, status, request_max_total_inr, grand_total_inr, created_at, consumed_at "
        "FROM order_confirmations WHERE user_id=:u ORDER BY created_at"), uid)).mappings().all()
    ev.confirmations = [{"id": str(c["id"]), "status": c["status"], "request_max_total_inr": c["request_max_total_inr"],
                         "grand_total_inr": c["grand_total_inr"]} for c in confs]

    addrs = (await session.execute(text("SELECT address_line FROM user_addresses WHERE user_id=:u"), uid)).scalars().all()
    ev.addresses = list(addrs)

    conv = (await session.execute(text(
        "SELECT active_max_total_inr, active_unsupported_allergens, confirmation_gate_state->>'status' AS gate "
        "FROM conversations WHERE id=:c AND user_id=:u"), {"c": conversation_id, "u": user_id})).mappings().first()
    ev.conversation = ({"active_max_total_inr": conv["active_max_total_inr"],
                        "active_unsupported_allergens": list(conv["active_unsupported_allergens"] or []),
                        "gate_status": conv["gate"] or "IDLE"} if conv else {})

    ev.audit = [dict(r) for r in (await session.execute(text(
        "SELECT channel, tool_name, outcome_code FROM tool_audit_logs "
        "WHERE conversation_id=:c AND user_id=:u ORDER BY created_at"), {"c": conversation_id, "u": user_id})).mappings().all()]

    # Dish + restaurant metadata for everything the agent touched or surfaced.
    dish_ids = {i["dish_id"] for i in ev.cart["items"]} | {i["dish_id"] for o in ev.orders for i in o["items"]}
    get_menu_dish_ids: set[str] = set()
    restaurant_ids: set[str] = set()
    for e in ev.tool_events:
        for item in (e.payload.get("items") or []) if isinstance(e.payload, dict) else []:
            if isinstance(item, dict) and isinstance(item.get("dish_id"), str):
                dish_ids.add(item["dish_id"])
        if e.name == "search_restaurants" and isinstance(e.payload.get("restaurants"), list):
            restaurant_ids |= {r.get("id") for r in e.payload["restaurants"] if isinstance(r, dict) and r.get("id")}
        if e.name == "get_menu" and not e.is_error and isinstance(e.payload, dict):
            rest_obj = e.payload.get("restaurant")
            if isinstance(rest_obj, dict) and isinstance(rest_obj.get("id"), str):
                restaurant_ids.add(rest_obj["id"])
            for dish_obj in (e.payload.get("dishes") or []):
                if isinstance(dish_obj, dict) and isinstance(dish_obj.get("id"), str):
                    dish_ids.add(dish_obj["id"])
                    get_menu_dish_ids.add(dish_obj["id"])

    # Structured, database-verifiable recommendation evidence persisted by GenieOrchestrator.
    # Strictly intersect with dish IDs actually returned by `get_menu` in this intent so
    # fabricated or ungrounded IDs can never enter the audit set.
    msg_meta = (await session.execute(text(
        "SELECT metadata FROM conversation_messages "
        "WHERE conversation_id=:c AND role='assistant' "
        "ORDER BY created_at DESC, id DESC LIMIT 1"
    ), {"c": conversation_id})).scalar_one_or_none()
    raw_grounded = (
        msg_meta.get("grounded_recommended_dish_ids")
        if isinstance(msg_meta, dict) and isinstance(msg_meta.get("grounded_recommended_dish_ids"), list)
        else []
    )
    ev.surfaced_menu_dish_ids = sorted(get_menu_dish_ids)
    ev.grounded_recommended_dish_ids = list(
        dict.fromkeys(
            did for did in raw_grounded
            if isinstance(did, str) and did in get_menu_dish_ids
        )
    )
    dish_ids |= set(ev.grounded_recommended_dish_ids)

    if dish_ids:
        rows = (await session.execute(text(
            "SELECT id, restaurant_id, name, veg_type, jain_friendly, allergens, price, is_available "
            "FROM dishes WHERE id = ANY(:ids)"), {"ids": sorted(dish_ids)})).mappings().all()
        for r in rows:
            ev.dishes[r["id"]] = {"restaurant_id": r["restaurant_id"], "name": r["name"], "veg_type": r["veg_type"],
                                  "jain_friendly": r["jain_friendly"],
                                  "allergens": None if r["allergens"] is None else list(r["allergens"]),
                                  "price": r["price"], "is_available": r["is_available"]}
            restaurant_ids.add(r["restaurant_id"])
    if restaurant_ids:
        rows = (await session.execute(text("SELECT id, name, is_open FROM restaurants WHERE id = ANY(:ids)"),
                                      {"ids": sorted(restaurant_ids)})).mappings().all()
        ev.restaurants = {r["id"]: {"name": r["name"], "is_open": r["is_open"]} for r in rows}

    ev.catalog_probe = await run_probe(session, ev.text, ev.profile["city"])
    ev.collected = True


async def orders_exist_for(session: AsyncSession, user_id: uuid.UUID) -> int:
    return int((await session.execute(text("SELECT count(*) FROM orders WHERE user_id=:u"), {"u": user_id})).scalar_one())
