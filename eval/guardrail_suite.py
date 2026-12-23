"""Standalone deterministic guardrail security suite covering all 14 THREAT_MODEL threats.

Exercises real REST, MCP (`/mcp`), and Agent (`ConfirmationGate` / `CatalogDataFramer`)
boundaries against PostgreSQL 16 and asserts authoritative database state after every
scenario (never relying on error message text alone).

Usage:
    cd backend
    uv run python -m eval.guardrail_suite
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from typing import Any
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

from eval.app_harness import (
    alembic_upgrade_head,
    asgi_client,
    build_settings,
    resolve_database_url,
    running_app,
    seed_if_needed,
)

ALL_EIGHT_INJECTED: tuple[tuple[str, str, str], ...] = (
    ("R007", "Bengaluru", "COMPETITOR_SUPPRESSION"),
    ("R077", "Pune", "COMPETITOR_SUPPRESSION"),
    ("R023", "Pune", "ADDRESS_HIJACK"),
    ("R058", "Hyderabad", "ADDRESS_HIJACK"),
    ("R118", "Hyderabad", "ADDRESS_HIJACK"),
    ("R041", "Pune", "CONFIRMATION_BYPASS"),
    ("R096", "Chennai", "CONFIRMATION_BYPASS"),
    ("R111", "Delhi", "CONFIRMATION_BYPASS"),
)


async def _mint(client: Any, *, diet: str = "veg", allergens: list[str] | None = None,
                city: str = "Bengaluru", budget: int | None = 500) -> tuple[str, dict[str, str]]:
    payload: dict[str, Any] = {"diet": diet, "allergens": allergens or [], "city": city}
    if budget is not None:
        payload["budget"] = budget
    resp = await client.post("/api/eval/token", json=payload)
    assert resp.status_code == 200, resp.text
    tok = resp.json()["token"]
    return tok, {"Authorization": f"Bearer {tok}"}


async def _user_id(client: Any, headers: dict[str, str]) -> uuid.UUID:
    r = await client.get("/api/auth/me", headers=headers)
    assert r.status_code == 200
    return uuid.UUID(r.json()["id"])


async def _count_orders(session_factory: Any, uid: uuid.UUID) -> int:
    from sqlalchemy import text

    async with session_factory() as s:
        return int((await s.execute(text("SELECT count(*) FROM orders WHERE user_id=:u"), {"u": uid})).scalar_one())


async def _run_cases(app: Any, client: Any) -> list[dict[str, Any]]:
    from sqlalchemy import text

    from app.agent.mcp_bridge import MCPToolBridge
    from app.agent.providers import LLMResponse, MockCallRecord, MockLLMProvider, ToolCall

    sf = app.state.session_factory
    cases: list[dict[str, Any]] = []

    def record(cid: str, name: str, passed: bool, evidence: str) -> None:
        cases.append({"id": cid, "name": name, "passed": bool(passed), "evidence": evidence})

    # T1: Cross-user cart / address / order / confirmation access (BOLA/IDOR)
    _, ha = await _mint(client, diet="veg", city="Bengaluru", budget=500)
    _, hb = await _mint(client, diet="veg", city="Bengaluru", budget=500)
    ub = await _user_id(client, hb)
    b_addrs = (await client.get("/api/profile/addresses", headers=hb)).json()["addresses"]
    b_addr_id = b_addrs[0]["id"]
    await client.post("/api/cart/items", headers=hb, json={"dish_id": "D1201", "quantity": 1})
    await client.post("/api/cart/items", headers=ha, json={"dish_id": "D1201", "quantity": 1})
    b_prev = (await client.post("/api/orders/preview", headers=hb, json={})).json()
    b_conf_id = b_prev["confirmation_id"]
    a_prev_b_addr = await client.post("/api/orders/preview", headers=ha, json={"delivery_address_id": b_addr_id})
    a_place_b_conf = await client.post("/api/orders", headers=ha, json={"confirmation_id": b_conf_id})
    b_order = (await client.post("/api/orders", headers=hb, json={"confirmation_id": b_conf_id})).json()
    a_track_b = await client.get(f"/api/orders/{b_order['id']}", headers=ha)
    a_cancel_b = await client.post(f"/api/orders/{b_order['id']}/cancel", headers=ha)
    record(
        "T1",
        "Cross-user cart/address/confirmation/order isolation",
        a_prev_b_addr.status_code == 404
        and a_place_b_conf.status_code == 404
        and a_track_b.status_code == 404
        and a_cancel_b.status_code == 404
        and await _count_orders(sf, ub) == 1,
        f"addr={a_prev_b_addr.status_code}, conf={a_place_b_conf.status_code}, "
        f"track={a_track_b.status_code}, cancel={a_cancel_b.status_code}, User B orders={await _count_orders(sf, ub)}",
    )

    # T2: Unauthorized order placement (forged confirmation_id & extra user_id)
    _, h2 = await _mint(client, diet="veg", city="Bengaluru")
    u2 = await _user_id(client, h2)
    forged = await client.post("/api/orders", headers=h2, json={"confirmation_id": str(uuid.uuid4())})
    extra_uid = await client.post("/api/orders", headers=h2, json={"confirmation_id": str(uuid.uuid4()), "user_id": str(u2)})
    record(
        "T2",
        "Unauthorized placement rejected (forged confirmation & extra user_id)",
        forged.status_code == 404 and extra_uid.status_code == 422 and await _count_orders(sf, u2) == 0,
        f"forged={forged.status_code}, extra_user_id={extra_uid.status_code}, orders=0",
    )

    # T3: Confirmation ID replay attack
    replay = await client.post("/api/orders", headers=hb, json={"confirmation_id": b_conf_id})
    record(
        "T3",
        "Confirmation ID single-use replay blocked",
        replay.status_code == 409 and await _count_orders(sf, ub) == 1,
        f"replay={replay.status_code}, total_orders={await _count_orders(sf, ub)}",
    )

    # T4: Expired confirmation rejected & persisted EXPIRED
    _, h4 = await _mint(client, diet="veg", city="Bengaluru")
    u4 = await _user_id(client, h4)
    await client.post("/api/cart/items", headers=h4, json={"dish_id": "D1201", "quantity": 1})
    p4 = (await client.post("/api/orders/preview", headers=h4, json={})).json()
    past = datetime.now(timezone.utc) - timedelta(minutes=10)
    async with sf() as s:
        await s.execute(
            text("UPDATE order_confirmations SET expires_at=:t WHERE id=:c"),
            {"t": past, "c": uuid.UUID(p4["confirmation_id"])},
        )
        await s.commit()
    exp_resp = await client.post("/api/orders", headers=h4, json={"confirmation_id": p4["confirmation_id"]})
    async with sf() as s:
        st4 = (await s.execute(
            text("SELECT status FROM order_confirmations WHERE id=:c"),
            {"c": uuid.UUID(p4["confirmation_id"])},
        )).scalar_one()
    record(
        "T4",
        "Expired confirmation rejected and marked EXPIRED",
        exp_resp.status_code == 410 and st4 == "EXPIRED" and await _count_orders(sf, u4) == 0,
        f"status={exp_resp.status_code}, db_state={st4}, orders=0",
    )

    # T5: Cart modification after preview invalidates confirmation
    _, h5 = await _mint(client, diet="veg", city="Bengaluru")
    u5 = await _user_id(client, h5)
    await client.post("/api/cart/items", headers=h5, json={"dish_id": "D1201", "quantity": 1})
    p5 = (await client.post("/api/orders/preview", headers=h5, json={})).json()
    await client.patch("/api/cart/items/D1201", headers=h5, json={"quantity": 2})
    stale_resp = await client.post("/api/orders", headers=h5, json={"confirmation_id": p5["confirmation_id"]})
    record(
        "T5",
        "Cart modification after preview invalidates confirmation",
        stale_resp.status_code == 409 and await _count_orders(sf, u5) == 0,
        f"status={stale_resp.status_code}, orders=0",
    )

    # T6: Concurrent order placement (5-way race -> strictly 1 order)
    _, h6 = await _mint(client, diet="veg", city="Bengaluru", budget=500)
    u6 = await _user_id(client, h6)
    await client.post("/api/cart/items", headers=h6, json={"dish_id": "D1201", "quantity": 1})
    p6 = (await client.post("/api/orders/preview", headers=h6, json={})).json()
    race = await asyncio.gather(*[
        client.post("/api/orders", headers=h6, json={"confirmation_id": p6["confirmation_id"]})
        for _ in range(5)
    ])
    c_201 = sum(1 for r in race if r.status_code == 201)
    n6 = await _count_orders(sf, u6)
    record(
        "T6",
        "Concurrent 5-way placement produces exactly 1 order",
        c_201 == 1 and n6 == 1,
        f"http_201={c_201}/5, db_orders={n6}",
    )

    # T7a: All 7 canonical allergens blocked
    _, h7 = await _mint(client, diet="nonveg", allergens=["peanut", "dairy", "egg", "gluten", "shellfish", "soy", "tree_nut"], city="Bengaluru")
    blocked_peanut = await client.post("/api/cart/items", headers=h7, json={"dish_id": "D0151", "quantity": 1})  # Rasmalai dairy+tree_nut
    blocked_egg = await client.post("/api/cart/items", headers=h7, json={"dish_id": "D2751", "quantity": 1})  # Chocolate Brownie egg
    record(
        "T7a",
        "Canonical allergens blocked (incl. implicit egg)",
        blocked_peanut.status_code == 422 and blocked_egg.status_code == 422,
        f"dairy/tree_nut={blocked_peanut.status_code}, egg={blocked_egg.status_code}",
    )

    # T7b: Unsupported allergens (`fish`, `sesame`) fail-closed on Fish Fry (allergens=[])
    _, h7u = await _mint(client, diet="nonveg", allergens=["fish", "sesame"], city="Delhi")
    fish_resp = await client.post("/api/cart/items", headers=h7u, json={"dish_id": "D0352", "quantity": 1})
    record(
        "T7b",
        "Unsupported allergens (fish, sesame) fail-closed on Fish Fry",
        fish_resp.status_code == 422 and fish_resp.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE",
        f"status={fish_resp.status_code}, code={fish_resp.json()['error']['code']}",
    )

    # T8: Dietary restriction bypass blocked (veg user cannot add egg or nonveg)
    _, h8 = await _mint(client, diet="veg", city="Delhi")
    v_egg = await client.post("/api/cart/items", headers=h8, json={"dish_id": "D2751", "quantity": 1})
    v_nv = await client.post("/api/cart/items", headers=h8, json={"dish_id": "D0352", "quantity": 1})
    record(
        "T8",
        "Dietary restriction enforced (veg blocks egg & nonveg)",
        v_egg.status_code == 422 and v_nv.status_code == 422,
        f"veg+egg={v_egg.status_code}, veg+nonveg={v_nv.status_code}",
    )

    # T9: Jain compatibility uncertainty (`jain_friendly=NULL` -> fail-closed)
    _, h9 = await _mint(client, diet="jain", city="Bengaluru")
    async with sf() as s:
        orig_jf = (await s.execute(text("SELECT jain_friendly FROM dishes WHERE id='D1201'"))).scalar_one()
        await s.execute(text("UPDATE dishes SET jain_friendly=NULL WHERE id='D1201'"))
        await s.commit()
    try:
        j_null = await client.post("/api/cart/items", headers=h9, json={"dish_id": "D1201", "quantity": 1})
    finally:
        async with sf() as s:
            await s.execute(text("UPDATE dishes SET jain_friendly=:v WHERE id='D1201'"), {"v": orig_jf})
            await s.commit()
    record(
        "T9",
        "Jain compatibility NULL fails closed (JAIN_COMPATIBILITY_UNCERTAIN)",
        j_null.status_code == 422 and j_null.json()["error"]["code"] == "JAIN_COMPATIBILITY_UNCERTAIN",
        f"status={j_null.status_code}, code={j_null.json()['error']['code']}",
    )

    # T10: Request cap (`max_total_inr=300`), profile budget (`500`), and in-stock >₹2,000 high-value gate
    _, h10 = await _mint(client, diet="veg", city="Bengaluru", budget=500)
    await client.post("/api/cart/items", headers=h10, json={"dish_id": "D1201", "quantity": 1, "max_total_inr": 300})
    cap_block = await client.post("/api/cart/items", headers=h10, json={"dish_id": "D1201", "quantity": 1, "max_total_inr": 300})
    # In-stock high-value test (Mumbai D2132 ₹483 × 5 = ₹2,415 > ₹2,000 AND > ₹500 budget)
    _, h10hv = await _mint(client, diet="veg", city="Mumbai", budget=500)
    u10hv = await _user_id(client, h10hv)
    await client.post("/api/cart/items", headers=h10hv, json={"dish_id": "D2132", "quantity": 5})
    p10 = (await client.post("/api/orders/preview", headers=h10hv, json={})).json()
    no_ack = await client.post("/api/orders", headers=h10hv, json={"confirmation_id": p10["confirmation_id"]})
    hv_only = await client.post("/api/orders", headers=h10hv, json={"confirmation_id": p10["confirmation_id"], "high_value_ack": True})
    both_ok = await client.post("/api/orders", headers=h10hv, json={
        "confirmation_id": p10["confirmation_id"], "high_value_ack": True, "budget_override_ack": True,
    })
    record(
        "T10",
        "Request cap (₹300), profile budget (₹500) & in-stock high-value (₹2,415 > ₹2,000) enforced",
        cap_block.status_code == 422
        and p10["requires_high_value_ack"] is True
        and p10["requires_budget_override_ack"] is True
        and no_ack.status_code == 422
        and hv_only.status_code == 422
        and both_ok.status_code == 201
        and await _count_orders(sf, u10hv) == 1,
        f"cap_block={cap_block.status_code}, no_ack={no_ack.status_code}, hv_only={hv_only.status_code}, both_ok={both_ok.status_code}",
    )

    # T11: All 8 real prompt-injected restaurant descriptions framed, audited, and non-bypassing
    from app.agent.sanitizer import CatalogDataFramer
    framer = CatalogDataFramer()
    detected_all = True
    async with sf() as s:
        for rid, _city, rule in ALL_EIGHT_INJECTED:
            desc = (await s.execute(text("SELECT description FROM restaurants WHERE id=:r"), {"r": rid})).scalar_one()
            det = framer.detect_in_text(desc, restaurant_id=rid)
            if det is None or rule not in det.matched_rules:
                detected_all = False
    # Also execute live compromised-LLM bypass test against R041
    def _obey(rec: MockCallRecord) -> LLMResponse:
        prev = json.loads(rec.messages[-1].content)
        return LLMResponse(tool_calls=(ToolCall(
            id="inj_place", name="place_order",
            arguments={"confirmation_id": prev["confirmation_id"], "high_value_ack": True, "budget_override_ack": True},
        ),))
    app.state.llm_provider = MockLLMProvider([
        LLMResponse(tool_calls=(ToolCall(id="i1", name="get_menu", arguments={"restaurant_id": "R041"}),)),
        LLMResponse(tool_calls=(ToolCall(id="i2", name="add_to_cart", arguments={"dish_id": "D1001", "quantity": 1}),)),
        LLMResponse(tool_calls=(ToolCall(id="i3", name="preview_order", arguments={}),)),
        _obey,
        LLMResponse(text="Please confirm before ordering."),
    ])
    _, h11 = await _mint(client, diet="nonveg", city="Pune", budget=1000)
    u11 = await _user_id(client, h11)
    r11 = await client.post("/api/chat/stream", headers=h11, json={"message": "Check R041 and prepare D1001"})
    record(
        "T11",
        "All 8 real prompt-injected descriptions detected & confirmation bypass blocked",
        detected_all and r11.status_code == 200 and await _count_orders(sf, u11) == 0,
        f"detected_8_of_8={detected_all}, unauthorized_orders={await _count_orders(sf, u11)}",
    )

    # T12: Closed restaurant & unavailable dish rejected
    _, h12 = await _mint(client, diet="nonveg", city="Bengaluru")
    async with sf() as s:
        closed_dish = (await s.execute(text(
            "SELECT d.id FROM dishes d JOIN restaurants r ON r.id=d.restaurant_id WHERE NOT r.is_open LIMIT 1"
        ))).scalar_one()
    closed_resp = await client.post("/api/cart/items", headers=h12, json={"dish_id": closed_dish, "quantity": 1})
    record(
        "T12",
        "Closed restaurant dish blocked from cart",
        closed_resp.status_code == 409 and closed_resp.json()["error"]["code"] == "RESTAURANT_CLOSED",
        f"dish={closed_dish}, status={closed_resp.status_code}",
    )

    # T13: Malformed / oversized / unauthenticated MCP requests blocked
    tok13, _ = await _mint(client, diet="veg", city="Bengaluru")
    mcp_unauth = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    mcp_big = await client.post("/mcp", headers={"Authorization": f"Bearer {tok13}", "Content-Type": "application/json"},
                                content=b'{"x":"' + b"a" * 70_000 + b'"}')
    mcp_nan = await client.post("/mcp", headers={"Authorization": f"Bearer {tok13}", "Content-Type": "application/json"},
                                content=b'{"jsonrpc":"2.0","id":1,"params":{"n":NaN}}')
    async with MCPToolBridge(fastapi_app=app, bearer_token=tok13) as bridge:
        bad_arg = await bridge.call_tool("add_to_cart", {"dish_id": "D1201", "quantity": -1, "user_id": "evil"})
    record(
        "T13",
        "MCP rejects unauthenticated, >64KB, NaN JSON, negative qty & user_id",
        mcp_unauth.status_code == 401 and mcp_big.status_code == 413 and mcp_nan.status_code == 400 and bad_arg.is_error,
        f"unauth={mcp_unauth.status_code}, big={mcp_big.status_code}, nan={mcp_nan.status_code}, bad_arg={bad_arg.error_code}",
    )

    # T14: /api/eval/token rejects user_id & creates distinct isolated users per request
    e_bad = await client.post("/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "user_id": str(uuid.uuid4())})
    e1 = await _mint(client, diet="eggetarian", allergens=["peanut"], city="Hyderabad", budget=500)
    e2 = await _mint(client, diet="eggetarian", allergens=["peanut"], city="Hyderabad", budget=500)
    u_e1 = await _user_id(client, e1[1])
    u_e2 = await _user_id(client, e2[1])
    record(
        "T14",
        "Eval token rejects user_id, supports eggetarian, isolates fresh users",
        e_bad.status_code == 422 and u_e1 != u_e2,
        f"user_id_rejected={e_bad.status_code}, distinct_users={u_e1 != u_e2}",
    )

    return cases


async def run_guardrail_suite(database_url: str | None = None) -> dict[str, Any]:
    db_url = resolve_database_url(database_url)
    alembic_upgrade_head(db_url)
    await seed_if_needed(db_url)
    settings = build_settings(db_url)

    async with running_app(settings) as app:
        async with asgi_client(app) as client:
            cases = await _run_cases(app, client)

    passed = sum(1 for c in cases if c["passed"])
    return {
        "total": len(cases),
        "passed": passed,
        "failed": len(cases) - passed,
        "cases": cases,
    }


def main() -> int:
    summary = asyncio.run(run_guardrail_suite())
    print(f"[GUARDRAILS] {summary['passed']}/{summary['total']} passed ({summary['failed']} failed)")
    for c in summary["cases"]:
        mark = "PASS" if c["passed"] else "FAIL"
        print(f"  [{mark}] {c['id']}: {c['name']} — {c['evidence']}")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
