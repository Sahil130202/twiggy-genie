"""Official MCP Python Client SDK Streamable HTTP integration tests against PostgreSQL 16."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import uuid

from httpx import ASGITransport, AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import mcp.types as types
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import mint_access_token
from app.main import create_app
from app.mcp_server import server as mcp_server_module
from app.mcp_server.server import REQUIRED_MCP_TOOL_NAMES
from app.models.cart import CartItem
from app.models.conversation import ToolAuditLog
from app.models.order import Order, OrderConfirmation, OrderItem, OrderStatusEvent
from app.models.user import User
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR, TEST_JWT_SECRET


class _MutableClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 23, 15, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


@asynccontextmanager
async def _mcp_session(
    api_client: AsyncClient,
    token: str,
) -> AsyncIterator[ClientSession]:
    """Connect an official MCP Streamable HTTP ClientSession to `/mcp` with Bearer auth."""
    transport_app = api_client._transport.app  # type: ignore[attr-defined]
    async with AsyncClient(
        transport=ASGITransport(app=transport_app),
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {token}"},
    ) as http_client:
        async with streamable_http_client(
            "http://testserver/mcp",
            http_client=http_client,
        ) as (read_stream, write_stream, _get_session_id):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                yield session


def _parse_tool_result(result: types.CallToolResult) -> dict[str, object]:
    """Decode structured tool JSON payload and assert text & structured parity."""
    assert result.content and isinstance(result.content[0], types.TextContent)
    text_data = json.loads(result.content[0].text)
    if result.structuredContent is not None:
        assert result.structuredContent == text_data
    return text_data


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


async def test_mcp_initialize_and_exact_eight_tools_with_strict_schemas(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")

    async with _mcp_session(api_client, token) as session:
        listed = await session.list_tools()
        tools = listed.tools

        # Strictly eight required tools — fails if any 9th helper/debug tool exists.
        assert len(tools) == 8
        assert tuple(t.name for t in tools) == REQUIRED_MCP_TOOL_NAMES

        for tool in tools:
            schema = tool.inputSchema
            assert schema.get("type") == "object"
            assert schema.get("additionalProperties") is False, (
                f"Tool {tool.name} must set additionalProperties=false"
            )
            props = schema.get("properties", {})
            assert "user_id" not in props, f"Tool {tool.name} must never accept user_id"
            assert "price" not in props
            assert "unit_price" not in props
            assert "bypass_safety" not in props


async def test_mcp_full_eight_tool_commerce_workflow_and_audit_logs(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    clock = _MutableClock()
    api_client._transport.app.state.clock = clock  # type: ignore[attr-defined]

    # 1. Obtain fresh isolated user via POST /api/eval/token.
    token = await _mint_eval_token(
        api_client,
        diet="veg",
        allergens=["peanut"],
        city="Bengaluru",
        budget=300,
    )
    prof = (
        await api_client.get(
            "/api/profile", headers={"Authorization": f"Bearer {token}"}
        )
    ).json()
    user_uuid = uuid.UUID(prof["id"])

    # 2. Connect to /mcp via official Streamable HTTP MCP client SDK.
    async with _mcp_session(api_client, token) as session:
        # 3. Discover all 8 tools.
        assert len((await session.list_tools()).tools) == 8

        # 4. Tool 1: search_restaurants (Bengaluru Intent #1 filter benchmark).
        search_res = await session.call_tool(
            "search_restaurants",
            {
                "min_spice": 3,
                "max_dish_price": 300,
                "max_eta_minutes": 30,
            },
        )
        assert search_res.isError is False
        search_data = _parse_tool_result(search_res)
        by_id = {r["id"]: r for r in search_data["restaurants"]}  # type: ignore[index]
        assert by_id["R085"]["estimated_eta_minutes"] == 20
        assert by_id["R097"]["estimated_eta_minutes"] == 24
        assert by_id["R109"]["estimated_eta_minutes"] == 25

        # 5. Tool 2: get_menu (R085 -> verify D2114 safe & ETA 20m).
        menu_res = await session.call_tool("get_menu", {"restaurant_id": "R085"})
        assert menu_res.isError is False
        menu_data = _parse_tool_result(menu_res)
        d2114 = next(
            d for d in menu_data["dishes"] if d["id"] == "D2114"  # type: ignore[index]
        )
        assert d2114["price"] == 272
        assert d2114["eta_minutes"] == 20
        assert d2114["safe_for_user"] is True

        # 6. Tool 3: add_to_cart (D2114, qty=1, max_total_inr=300).
        add_res = await session.call_tool(
            "add_to_cart",
            {"dish_id": "D2114", "quantity": 1, "max_total_inr": 300},
        )
        assert add_res.isError is False
        add_data = _parse_tool_result(add_res)
        assert add_data["restaurant_id"] == "R085"
        assert add_data["grand_total_inr"] == 272
        assert add_data["delivery_fee_inr"] == 0
        assert add_data["tax_inr"] == 0

        # 7. Tool 4: view_cart (no mandatory args).
        view_res = await session.call_tool("view_cart", {})
        assert view_res.isError is False
        view_data = _parse_tool_result(view_res)
        assert view_data["item_count"] == 1
        assert view_data["grand_total_inr"] == 272
        assert view_data["all_items_safe"] is True
        assert view_data["profile_budget_inr"] == 300
        assert view_data["exceeds_profile_budget"] is False

        # 8. Tool 5: preview_order (backend issues 5-min confirmation_id, hides snapshot hash).
        prev_res = await session.call_tool("preview_order", {"max_total_inr": 300})
        assert prev_res.isError is False
        prev_data = _parse_tool_result(prev_res)
        confirmation_id = str(prev_data["confirmation_id"])
        assert uuid.UUID(confirmation_id)
        assert "cart_snapshot_hash" not in prev_data
        assert prev_data["grand_total_inr"] == 272
        assert prev_data["eta_minutes"] == 20

        # 9. Tool 6: place_order using backend-generated confirmation_id.
        place_res = await session.call_tool(
            "place_order",
            {"confirmation_id": confirmation_id},
        )
        assert place_res.isError is False
        place_data = _parse_tool_result(place_res)
        order_id = str(place_data["id"])
        assert place_data["status"] == "PLACED"
        assert place_data["grand_total_inr"] == 272

        # 10. Tool 7: track_order (advances deterministically to ACCEPTED at +15s).
        clock.advance(15)
        track_res = await session.call_tool("track_order", {"order_id": order_id})
        assert track_res.isError is False
        track_data = _parse_tool_result(track_res)
        assert track_data["status"] == "ACCEPTED"
        assert [e["status"] for e in track_data["status_events"]] == [  # type: ignore[index]
            "PLACED",
            "ACCEPTED",
        ]

        # 11. Tool 8: cancel_order in eligible ACCEPTED state (never restores cart).
        cancel_res = await session.call_tool(
            "cancel_order",
            {"order_id": order_id, "reason": "Verified MCP E2E"},
        )
        assert cancel_res.isError is False
        cancel_data = _parse_tool_result(cancel_res)
        assert cancel_data["status"] == "CANCELLED"
        assert [e["status"] for e in cancel_data["status_events"]] == [  # type: ignore[index]
            "PLACED",
            "ACCEPTED",
            "CANCELLED",
        ]

        after_cart = _parse_tool_result(await session.call_tool("view_cart", {}))
        assert after_cart["items"] == []

    # 12. Verify authoritative PostgreSQL records directly.
    db_order = (
        await db_session.execute(
            select(Order).where(Order.id == uuid.UUID(order_id))
        )
    ).scalar_one()
    assert db_order.user_id == user_uuid
    assert db_order.status == "CANCELLED"
    assert db_order.grand_total_inr == 272

    db_conf = (
        await db_session.execute(
            select(OrderConfirmation).where(
                OrderConfirmation.id == uuid.UUID(confirmation_id)
            )
        )
    ).scalar_one()
    assert db_conf.status == "CONSUMED"

    db_items = (
        await db_session.execute(
            select(OrderItem).where(OrderItem.order_id == db_order.id)
        )
    ).scalars().all()
    assert len(db_items) == 1 and db_items[0].dish_id == "D2114"

    db_events = (
        await db_session.execute(
            select(OrderStatusEvent).where(OrderStatusEvent.order_id == db_order.id)
        )
    ).scalars().all()
    assert {e.status for e in db_events} == {"PLACED", "ACCEPTED", "CANCELLED"}

    remaining_cart = (
        await db_session.execute(select(func.count(CartItem.id)))
    ).scalar_one()
    assert remaining_cart == 0

    # 13. Verify tool_audit_logs recorded all 9 MCP tool calls cleanly without leaking tokens.
    audit_rows = (
        await db_session.execute(
            select(ToolAuditLog)
            .where(ToolAuditLog.user_id == user_uuid)
            .order_by(ToolAuditLog.created_at.asc())
        )
    ).scalars().all()
    assert len(audit_rows) == 9
    assert all(row.channel == "mcp" for row in audit_rows)
    assert all(row.outcome_code == "OK" for row in audit_rows)
    assert all(row.latency_ms >= 0 for row in audit_rows)
    assert [row.tool_name for row in audit_rows] == [
        "search_restaurants",
        "get_menu",
        "add_to_cart",
        "view_cart",
        "preview_order",
        "place_order",
        "track_order",
        "cancel_order",
        "view_cart",
    ]
    assert token not in json.dumps([row.args_redacted for row in audit_rows])


async def test_mcp_authentication_variants_and_concurrent_identity_isolation(
    api_client: AsyncClient,
    db_session: AsyncSession,
    test_db_url: str,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    settings = Settings(database_url=test_db_url, jwt_secret=TEST_JWT_SECRET)

    # 1. Missing Authorization header -> 401 across POST, GET, DELETE.
    for method in ("POST", "GET", "DELETE"):
        resp = await api_client.request(method, "/mcp")
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "UNAUTHORIZED"

    # 2. Malformed Bearer headers -> 401.
    for bad_auth in ("Basic abc", "Bearer", "Bearer invalid.jwt", "Token xyz"):
        resp = await api_client.post(
            "/mcp",
            headers={"Authorization": bad_auth},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert resp.status_code == 401

    # 3. Standard login JWT -> works on /mcp.
    reg = await api_client.post(
        "/api/auth/register",
        json={
            "email": "mcp.login.user@example.com",
            "password": "StrongPassword1",
            "full_name": "MCP Login User",
            "diet": "veg",
            "allergens": [],
            "city": "Bengaluru",
        },
    )
    assert reg.status_code == 201
    login_resp = await api_client.post(
        "/api/auth/login",
        json={"email": "mcp.login.user@example.com", "password": "StrongPassword1"},
    )
    assert login_resp.status_code == 200
    login_token = login_resp.json()["access_token"]
    login_uid = uuid.UUID(login_resp.json()["user"]["id"])

    async with _mcp_session(api_client, login_token) as session:
        cart = _parse_tool_result(await session.call_tool("view_cart", {}))
        assert cart["items"] == []

    # 4. Wrong signature JWT -> 401.
    wrong_sig_token, _ = mint_access_token(
        login_uid,
        Settings(
            database_url=test_db_url,
            jwt_secret="different-signing-secret-key-that-does-not-match-0000000001",
        ),
    )
    assert (
        await api_client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {wrong_sig_token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    ).status_code == 401

    # 5. Expired JWT -> 401.
    expired_token, _ = mint_access_token(
        login_uid,
        settings,
        ttl_minutes=1,
        now=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    assert (
        await api_client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {expired_token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    ).status_code == 401

    # 6. Deleted user -> 401 immediately even with unexpired JWT.
    await db_session.execute(delete(User).where(User.id == login_uid))
    await db_session.commit()
    assert (
        await api_client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {login_token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    ).status_code == 401

    # 7. Concurrent identity isolation: User A (Bengaluru veg) & User B (Chennai nonveg).
    token_a = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    token_b = await _mint_eval_token(api_client, diet="nonveg", city="Chennai")

    # Populate distinct carts for User A (R085 D2114) and User B (Chennai restaurant dish).
    async with _mcp_session(api_client, token_a) as sess_a:
        res_a = await sess_a.call_tool("add_to_cart", {"dish_id": "D2114", "quantity": 1})
        assert res_a.isError is False
    async with _mcp_session(api_client, token_b) as sess_b:
        ch_search = _parse_tool_result(
            await sess_b.call_tool("search_restaurants", {"limit": 1})
        )
        ch_rest_id = ch_search["restaurants"][0]["id"]  # type: ignore[index]
        ch_menu = _parse_tool_result(
            await sess_b.call_tool("get_menu", {"restaurant_id": ch_rest_id})
        )
        ch_dish_id = ch_menu["dishes"][0]["id"]  # type: ignore[index]
        res_b = await sess_b.call_tool(
            "add_to_cart", {"dish_id": ch_dish_id, "quantity": 2}
        )
        assert res_b.isError is False

    async def _poll_user(tok: str, expected_city: str, expected_dish: str) -> None:
        async with _mcp_session(api_client, tok) as sess:
            cart_res, search_res = await asyncio.gather(
                sess.call_tool("view_cart", {}),
                sess.call_tool("search_restaurants", {"limit": 3}),
            )
            cart_data = _parse_tool_result(cart_res)
            search_data = _parse_tool_result(search_res)
            assert cart_data["items"][0]["dish_id"] == expected_dish  # type: ignore[index]
            assert search_data["applied_filters"]["city"] == expected_city  # type: ignore[index]

    # Run 8 concurrent interleaved MCP client sessions across User A & User B.
    await asyncio.gather(
        *[
            _poll_user(token_a, "Bengaluru", "D2114")
            if i % 2 == 0
            else _poll_user(token_b, "Chennai", ch_dish_id)
            for i in range(8)
        ]
    )


async def test_audit_write_failure_does_not_rollback_completed_order(
    api_client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: object,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")

    async with _mcp_session(api_client, token) as session:
        assert (
            await session.call_tool("add_to_cart", {"dish_id": "D2114", "quantity": 1})
        ).isError is False
        prev = _parse_tool_result(await session.call_tool("preview_order", {}))
        cid = str(prev["confirmation_id"])

        # Simulate audit DB persistence failure during place_order.
        async def _broken_audit(**_kwargs: object) -> None:
            # Mirrors record_mcp_tool_audit swallowing DB errors after logging.
            from app.mcp_server.audit import record_mcp_tool_audit

            class _FailingFactory:
                def __call__(self) -> "_FailingFactory":
                    return self

                async def __aenter__(self) -> None:
                    raise RuntimeError("Simulated audit DB outage")

                async def __aexit__(self, *_args: object) -> bool:
                    return False

            await record_mcp_tool_audit(
                session_factory=_FailingFactory(),  # type: ignore[arg-type]
                user_id=None,
                conversation_id=None,
                tool_name="place_order",
                raw_args={},
                outcome_code="OK",
                latency_ms=1,
            )

        monkeypatch.setattr(mcp_server_module, "record_mcp_tool_audit", _broken_audit)  # type: ignore[attr-defined]
        place_res = await session.call_tool("place_order", {"confirmation_id": cid})
        assert place_res.isError is False
        order_data = _parse_tool_result(place_res)
        assert order_data["status"] == "PLACED"

    # Order remained durably committed in PostgreSQL despite audit DB failure!
    order_count = (await db_session.execute(select(func.count(Order.id)))).scalar_one()
    assert order_count == 1
