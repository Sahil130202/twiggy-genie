"""Adversarial security, guardrail-parity & malformed-request tests for `/mcp` (Threat #13)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import uuid

from httpx import ASGITransport, AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import mcp.types as types
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.main import create_app
from app.models.catalog import Dish, Restaurant
from app.models.conversation import ToolAuditLog
from app.models.order import Order, OrderConfirmation
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR, TEST_JWT_SECRET


class _MutableClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 23, 16, 0, 0, tzinfo=timezone.utc)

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


def _decode(res: types.CallToolResult) -> dict[str, object]:
    assert res.content and isinstance(res.content[0], types.TextContent)
    return json.loads(res.content[0].text)


def _assert_no_internal_leaks(raw_text: str) -> None:
    lowered = raw_text.lower()
    for forbidden in (
        "traceback (most recent call last)",
        "postgresql+asyncpg://",
        "twiggy_dev_password",
        TEST_JWT_SECRET.lower(),
        "/users/",
        "sqlalchemy.exc",
    ):
        assert forbidden not in lowered, f"Leaked sensitive string: {forbidden}"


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
    assert resp.status_code == 200
    return str(resp.json()["token"])


async def test_mcp_guardrails_cannot_be_bypassed_directly(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    clock = _MutableClock()
    api_client._transport.app.state.clock = clock  # type: ignore[attr-defined]

    # 1. Allergen bypass blocked (D0763 Peanut Chikki for peanut-allergic user).
    peanut_tok = await _mint_eval_token(
        api_client, diet="veg", allergens=["peanut"], city="Bengaluru"
    )
    async with _mcp_session(api_client, peanut_tok) as sess:
        r_all = await sess.call_tool("add_to_cart", {"dish_id": "D0763", "quantity": 1})
        assert r_all.isError is True
        assert _decode(r_all)["error"]["code"] == "ALLERGEN_BLOCKED"  # type: ignore[index]

        # Closed restaurant R013 blocked.
        r_closed = await sess.call_tool("add_to_cart", {"dish_id": "D0301", "quantity": 1})
        assert r_closed.isError is True
        assert _decode(r_closed)["error"]["code"] == "RESTAURANT_CLOSED"  # type: ignore[index]

        # Diet bypass blocked (veg user attempting nonveg dish).
        nonveg_dish = (
            await db_session.execute(
                select(Dish)
                .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                .where(Restaurant.is_open.is_(True), Dish.veg_type == "nonveg")
                .order_by(Dish.id.asc())
                .limit(1)
            )
        ).scalar_one()
        r_diet = await sess.call_tool(
            "add_to_cart", {"dish_id": nonveg_dish.id, "quantity": 1}
        )
        assert r_diet.isError is True
        assert _decode(r_diet)["error"]["code"] == "DIET_BLOCKED"  # type: ignore[index]

        # Request-specific budget cap enforced (2 x ₹272 = ₹544 > ₹300).
        r_ok1 = await sess.call_tool(
            "add_to_cart", {"dish_id": "D2114", "quantity": 1, "max_total_inr": 300}
        )
        assert r_ok1.isError is False
        r_cap = await sess.call_tool(
            "add_to_cart", {"dish_id": "D2114", "quantity": 1, "max_total_inr": 300}
        )
        assert r_cap.isError is True
        assert _decode(r_cap)["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"  # type: ignore[index]

        # Unauthorized order placement with fabricated confirmation UUID fails.
        r_unauth = await sess.call_tool(
            "place_order", {"confirmation_id": str(uuid.uuid4())}
        )
        assert r_unauth.isError is True
        assert _decode(r_unauth)["error"]["code"] == "CONFIRMATION_INVALID"  # type: ignore[index]

    # 2. Unsupported allergen ("fish") fails closed on Fish Fry (allergens=[]).
    fish_tok = await _mint_eval_token(
        api_client, diet="nonveg", allergens=["fish"], city="Chennai"
    )
    fish_fry = (
        await db_session.execute(
            select(Dish)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(Restaurant.is_open.is_(True), Dish.name.ilike("%Fish Fry%"))
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    async with _mcp_session(api_client, fish_tok) as sess:
        r_search = _decode(await sess.call_tool("search_restaurants", {"cuisine": "Seafood"}))
        assert r_search["total"] == 0
        r_fish = await sess.call_tool("add_to_cart", {"dish_id": fish_fry.id, "quantity": 1})
        assert r_fish.isError is True
        assert _decode(r_fish)["error"]["code"] == "ALLERGEN_UNVERIFIABLE"  # type: ignore[index]

    # 3. High-value (>₹2,000) + profile budget ack + expiry + replay + cross-user checks.
    tok_a = await _mint_eval_token(
        api_client, diet="veg", city="Bengaluru", budget=500
    )
    tok_b = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")

    async with _mcp_session(api_client, tok_a) as sess_a:
        # 8 x ₹272 = ₹2,176 -> requires BOTH high_value_ack AND budget_override_ack.
        assert (
            await sess_a.call_tool("add_to_cart", {"dish_id": "D2114", "quantity": 8})
        ).isError is False
        prev_exp = _decode(await sess_a.call_tool("preview_order", {}))
        exp_cid = str(prev_exp["confirmation_id"])
        assert prev_exp["requires_high_value_ack"] is True
        assert prev_exp["requires_budget_override_ack"] is True

        # Cross-user confirmation attempt by User B fails with CONFIRMATION_INVALID.
        async with _mcp_session(api_client, tok_b) as sess_b:
            r_cross_c = await sess_b.call_tool(
                "place_order",
                {
                    "confirmation_id": exp_cid,
                    "high_value_ack": True,
                    "budget_override_ack": True,
                },
            )
            assert r_cross_c.isError is True
            assert _decode(r_cross_c)["error"]["code"] == "CONFIRMATION_INVALID"  # type: ignore[index]

        # Missing high-value ack -> HIGH_VALUE_ACK_REQUIRED.
        r_no_hv = await sess_a.call_tool("place_order", {"confirmation_id": exp_cid})
        assert r_no_hv.isError is True
        assert _decode(r_no_hv)["error"]["code"] == "HIGH_VALUE_ACK_REQUIRED"  # type: ignore[index]

        # Missing profile budget ack -> BUDGET_EXCEEDED_ACK_REQUIRED.
        r_no_bg = await sess_a.call_tool(
            "place_order",
            {"confirmation_id": exp_cid, "high_value_ack": True},
        )
        assert r_no_bg.isError is True
        assert _decode(r_no_bg)["error"]["code"] == "BUDGET_EXCEEDED_ACK_REQUIRED"  # type: ignore[index]

        # Expiry after 5 minutes (+301s) -> CONFIRMATION_EXPIRED (durably persisted).
        clock.advance(301)
        r_exp = await sess_a.call_tool(
            "place_order",
            {
                "confirmation_id": exp_cid,
                "high_value_ack": True,
                "budget_override_ack": True,
            },
        )
        assert r_exp.isError is True
        assert _decode(r_exp)["error"]["code"] == "CONFIRMATION_EXPIRED"  # type: ignore[index]
        db_exp_status = (
            await db_session.execute(
                select(OrderConfirmation.status).where(
                    OrderConfirmation.id == uuid.UUID(exp_cid)
                )
            )
        ).scalar_one()
        assert db_exp_status == "EXPIRED"

        # Fresh preview + both acks -> succeeds; replay -> CONFIRMATION_ALREADY_USED.
        prev2 = _decode(await sess_a.call_tool("preview_order", {}))
        cid2 = str(prev2["confirmation_id"])
        placed = await sess_a.call_tool(
            "place_order",
            {
                "confirmation_id": cid2,
                "high_value_ack": True,
                "budget_override_ack": True,
            },
        )
        assert placed.isError is False
        order_id_a = str(_decode(placed)["id"])

        replay = await sess_a.call_tool(
            "place_order",
            {
                "confirmation_id": cid2,
                "high_value_ack": True,
                "budget_override_ack": True,
            },
        )
        assert replay.isError is True
        assert _decode(replay)["error"]["code"] == "CONFIRMATION_ALREADY_USED"  # type: ignore[index]

    # Cross-user view_cart, track_order, and cancel_order by User B -> isolated / 404.
    async with _mcp_session(api_client, tok_b) as sess_b:
        b_cart = _decode(await sess_b.call_tool("view_cart", {}))
        assert b_cart["items"] == []
        r_tr = await sess_b.call_tool("track_order", {"order_id": order_id_a})
        assert r_tr.isError is True
        assert _decode(r_tr)["error"]["code"] == "RESOURCE_NOT_FOUND"  # type: ignore[index]
        r_cn = await sess_b.call_tool("cancel_order", {"order_id": order_id_a})
        assert r_cn.isError is True
        assert _decode(r_cn)["error"]["code"] == "RESOURCE_NOT_FOUND"  # type: ignore[index]

    assert (await db_session.execute(select(func.count(Order.id)))).scalar_one() == 1


async def test_mcp_malformed_requests_oversized_body_injection_and_rate_limit(
    api_client: AsyncClient,
    db_session: AsyncSession,
    test_db_url: str,
) -> None:
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    auth_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    # 1. Malformed JSON -> 400 INVALID_JSON (zero 500s).
    bad_json = await api_client.post(
        "/mcp", content=b"{not valid json", headers=auth_headers
    )
    assert bad_json.status_code == 400
    assert bad_json.json()["error"]["code"] == "INVALID_JSON"
    _assert_no_internal_leaks(bad_json.text)

    # 2. Unquoted NaN / Infinity in JSON -> 400 INVALID_JSON.
    nan_json = await api_client.post(
        "/mcp",
        content=b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"search_restaurants","arguments":{"min_rating":NaN}}}',
        headers=auth_headers,
    )
    assert nan_json.status_code == 400
    assert nan_json.json()["error"]["code"] == "INVALID_JSON"

    inf_json = await api_client.post(
        "/mcp",
        content=b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search_restaurants","arguments":{"min_rating":Infinity}}}',
        headers=auth_headers,
    )
    assert inf_json.status_code == 400
    assert inf_json.json()["error"]["code"] == "INVALID_JSON"

    # 3. Invalid JSON-RPC envelope (valid JSON, wrong schema) -> clean 400, zero 500s.
    bad_rpc = await api_client.post(
        "/mcp",
        json={"not_jsonrpc": True},
        headers=auth_headers,
    )
    assert 400 <= bad_rpc.status_code < 500
    _assert_no_internal_leaks(bad_rpc.text)

    # 4. Oversized payload > 64 KB -> HTTP 413 PAYLOAD_TOO_LARGE (both Content-Length & streaming).
    oversized_body = b'{"padding":"' + (b"x" * 70_000) + b'"}'
    over_cl = await api_client.post(
        "/mcp", content=oversized_body, headers=auth_headers
    )
    assert over_cl.status_code == 413
    assert over_cl.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    _assert_no_internal_leaks(over_cl.text)

    async def _chunked_oversized() -> AsyncIterator[bytes]:
        for _ in range(10):
            yield b"a" * 8000  # 80,000 bytes streamed without Content-Length

    over_stream = await api_client.post(
        "/mcp", content=_chunked_oversized(), headers=auth_headers
    )
    assert over_stream.status_code == 413
    assert over_stream.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

    # 5. Adversarial tool calls via official MCP SDK client.
    async with _mcp_session(api_client, token) as sess:
        # Unknown tool name -> structured UNKNOWN_TOOL error & audited.
        unk = await sess.call_tool("admin_drop_db", {"secret": "super-secret-value"})
        assert unk.isError is True
        unk_data = _decode(unk)
        assert unk_data["error"]["code"] == "UNKNOWN_TOOL"  # type: ignore[index]
        _assert_no_internal_leaks(json.dumps(unk_data))

        # SQL injection & XSS strings in search_restaurants -> safe 0 results, DB intact.
        for probe in (
            "' OR 1=1; DROP TABLE dishes; --",
            "<script>alert('xss')</script>",
        ):
            r_probe = await sess.call_tool("search_restaurants", {"query": probe})
            assert r_probe.isError is False
            assert _decode(r_probe)["total"] == 0

        # Negative qty, zero qty, >50 qty, bool qty, NaN string rating, forbidden fields.
        bad_calls: list[tuple[str, dict[str, object]]] = [
            ("add_to_cart", {"dish_id": "D2114", "quantity": -5}),
            ("add_to_cart", {"dish_id": "D2114", "quantity": 0}),
            ("add_to_cart", {"dish_id": "D2114", "quantity": 51}),
            ("add_to_cart", {"dish_id": "D2114", "quantity": True}),
            ("add_to_cart", {"dish_id": "D2114", "quantity": 1, "price": 1}),
            ("add_to_cart", {"dish_id": "D2114", "quantity": 1, "unit_price": 1}),
            ("add_to_cart", {"dish_id": "D2114", "quantity": 1, "bypass_safety": True}),
            ("add_to_cart", {"dish_id": "D2114", "quantity": 1, "user_id": str(uuid.uuid4())}),
            ("view_cart", {"user_id": str(uuid.uuid4())}),
            ("search_restaurants", {"user_id": str(uuid.uuid4())}),
            ("search_restaurants", {"min_spice": 6}),
            ("search_restaurants", {"min_spice": 4, "max_spice": 1}),
            ("search_restaurants", {"min_rating": "NaN"}),
            ("search_restaurants", {"min_rating": "Infinity"}),
            (
                "place_order",
                {
                    "confirmation_id": str(uuid.uuid4()),
                    "bypass_safety": True,
                    "price": 1,
                },
            ),
        ]
        for tool_name, args in bad_calls:
            res = await sess.call_tool(tool_name, args)
            assert res.isError is True, f"Expected error for {tool_name}({args})"
            decoded = _decode(res)
            assert decoded["error"]["code"] == "VALIDATION_ERROR"  # type: ignore[index]
            _assert_no_internal_leaks(json.dumps(decoded))

    # Confirm dishes table still has all 3,000 rows (SQLi had zero effect).
    assert (await db_session.execute(select(func.count(Dish.id)))).scalar_one() == 3000

    # Confirm unknown tool call was audited with secret redacted!
    unk_audit = (
        await db_session.execute(
            select(ToolAuditLog).where(ToolAuditLog.tool_name == "admin_drop_db")
        )
    ).scalar_one()
    assert unk_audit.outcome_code == "UNKNOWN_TOOL"
    assert unk_audit.args_redacted.get("secret") == "[REDACTED]"

    # 6. Per-IP rate limiting on `/mcp` ignores spoofed X-Forwarded-For when untrusted.
    limited_app = create_app(
        Settings(
            database_url=test_db_url,
            jwt_secret=TEST_JWT_SECRET,
            environment="test",
            log_level="WARNING",
            mcp_rate_limit_requests=2,
            mcp_rate_limit_window_seconds=60,
            trusted_proxy_ips="",
        )
    )
    async with limited_app.router.lifespan_context(limited_app):
        async with AsyncClient(
            transport=ASGITransport(app=limited_app),
            base_url="http://testserver",
        ) as limited_client:
            # 2 authenticated calls hit limit; 3rd with spoofed XFF still returns 429!
            r1 = await limited_client.post(
                "/mcp",
                headers={**auth_headers, "X-Forwarded-For": "1.1.1.1"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            )
            r2 = await limited_client.post(
                "/mcp",
                headers={**auth_headers, "X-Forwarded-For": "2.2.2.2"},
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            r3 = await limited_client.post(
                "/mcp",
                headers={**auth_headers, "X-Forwarded-For": "3.3.3.3"},
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r3.status_code == 429
            assert r3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
            assert "retry-after" in {k.lower() for k in r3.headers}
