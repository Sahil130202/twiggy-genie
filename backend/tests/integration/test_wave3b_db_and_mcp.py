"""Wave 3B Database Constraints, Concurrency, Sanitisation, MCP Efficiency & EXPLAIN Tests.

Covers:
- F-03: PostgreSQL UNIQUE(order_id, status) on order_status_events.
- F-16: Financial arithmetic CHECKs, cancelled_at consistency, Cart.version >= 1,
        concurrency-safe single-restaurant cart triggers, and optional expected_version.
- F-17: Conversation updated_at bump on browse turns, value-level secret scrubbing in
        tool_audit_logs & metadata, and zero cart_snapshot_hash in message history.
- F-20: Consolidated 1-query MCP auth+conversation lookup (zero duplicate SELECT users),
        PostgreSQL index presence, and real EXPLAIN ANALYZE on an enlarged catalogue.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.agent.providers.base import LLMResponse, LLMUsage, ToolCall
from app.agent.providers.mock import MockLLMProvider
from app.core.config import Settings
from app.main import create_app
from app.mcp_server.audit import sanitize_tool_args
from app.models.cart import Cart, CartItem
from app.models.catalog import Dish, Restaurant
from app.models.conversation import Conversation, ConversationMessage, ToolAuditLog
from app.models.order import Order, OrderConfirmation, OrderItem, OrderStatusEvent
from app.seed.load_dataset import seed_dataset

DATASET_DIR = Path(__file__).resolve().parents[3] / "data" / "twiggy_genie_v1"
TEST_JWT_SECRET = "wave3b-test-secret-with-plenty-of-entropy-0123456789abcdef"


async def _mint_eval_token(
    client: AsyncClient,
    *,
    diet: str = "nonveg",
    city: str = "Bengaluru",
) -> str:
    res = await client.post(
        "/api/eval/token",
        json={"diet": diet, "allergens": [], "city": city, "budget": 1000},
    )
    assert res.status_code == 200, res.text
    return str(res.json()["token"])


# ==============================================================================
# F-03 & F-16: Direct PostgreSQL Constraint & Trigger Rejection Tests
# ==============================================================================


async def test_f03_and_f16_direct_postgresql_constraints_and_cart_triggers(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """PostgreSQL directly rejects duplicate lifecycle events, bad arithmetic, bad cancel state, version<1, and cross-restaurant carts."""
    await seed_dataset(db_session, DATASET_DIR)

    token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    headers = {"Authorization": f"Bearer {token}"}
    me = (await api_client.get("/api/auth/me", headers=headers)).json()
    user_id = uuid.UUID(me["id"])

    r001_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R001", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    r085_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R085", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    r001_dish_id = r001_dish.id
    r001_dish_name = r001_dish.name
    r085_dish_id = r085_dish.id

    # Place one real order so we have valid Order / OrderConfirmation rows to probe against.
    assert (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": r001_dish_id, "quantity": 1},
            headers=headers,
        )
    ).status_code == 200
    conf_id = (
        await api_client.post("/api/orders/preview", json={}, headers=headers)
    ).json()["confirmation_id"]
    order_id = uuid.UUID(
        (
            await api_client.post(
                "/api/orders",
                json={"confirmation_id": conf_id},
                headers=headers,
            )
        ).json()["id"]
    )

    # 1. F-03: Duplicate (order_id, status) in order_status_events rejected by PostgreSQL UNIQUE constraint.
    with pytest.raises(IntegrityError) as exc_f03:
        async with db_session.begin_nested():
            db_session.add(
                OrderStatusEvent(
                    order_id=order_id,
                    status="PLACED",
                    note="Duplicate PLACED event",
                )
            )
            await db_session.flush()
    assert "uq_order_status_events_order_id_status" in str(exc_f03.value)

    # 2. F-16: OrderConfirmation arithmetic mismatch rejected.
    with pytest.raises(IntegrityError) as exc_conf_arith:
        async with db_session.begin_nested():
            db_session.add(
                OrderConfirmation(
                    user_id=user_id,
                    restaurant_id="R001",
                    cart_snapshot_hash="a" * 64,
                    snapshot_payload={},
                    subtotal_inr=300,
                    delivery_fee_inr=0,
                    tax_inr=0,
                    grand_total_inr=1,  # Violates grand_total = subtotal + fee + tax!
                    eta_minutes=20,
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                )
            )
            await db_session.flush()
    assert "ck_order_confirmations_grand_total_arithmetic" in str(exc_conf_arith.value)

    # 3. F-16: Order arithmetic mismatch rejected.
    valid_conf = OrderConfirmation(
        user_id=user_id,
        restaurant_id="R001",
        cart_snapshot_hash="b" * 64,
        snapshot_payload={},
        subtotal_inr=200,
        delivery_fee_inr=0,
        tax_inr=0,
        grand_total_inr=200,
        eta_minutes=20,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db_session.add(valid_conf)
    await db_session.flush()

    with pytest.raises(IntegrityError) as exc_ord_arith:
        async with db_session.begin_nested():
            db_session.add(
                Order(
                    user_id=user_id,
                    restaurant_id="R001",
                    confirmation_id=valid_conf.id,
                    delivery_address_snapshot="Home",
                    delivery_lat=12.97,
                    delivery_lng=77.59,
                    subtotal_inr=200,
                    delivery_fee_inr=0,
                    tax_inr=0,
                    grand_total_inr=199,
                    eta_minutes=20,
                    status="PLACED",
                )
            )
            await db_session.flush()
    assert "ck_orders_grand_total_arithmetic" in str(exc_ord_arith.value)

    # 4. F-16: Order CANCELLED without cancelled_at (and PLACED with cancelled_at) rejected.
    with pytest.raises(IntegrityError) as exc_cancel1:
        async with db_session.begin_nested():
            db_session.add(
                Order(
                    user_id=user_id,
                    restaurant_id="R001",
                    confirmation_id=valid_conf.id,
                    delivery_address_snapshot="Home",
                    delivery_lat=12.97,
                    delivery_lng=77.59,
                    subtotal_inr=200,
                    delivery_fee_inr=0,
                    tax_inr=0,
                    grand_total_inr=200,
                    eta_minutes=20,
                    status="CANCELLED",
                    cancelled_at=None,
                )
            )
            await db_session.flush()
    assert "ck_orders_cancelled_at_consistency" in str(exc_cancel1.value)

    with pytest.raises(IntegrityError) as exc_cancel2:
        async with db_session.begin_nested():
            db_session.add(
                Order(
                    user_id=user_id,
                    restaurant_id="R001",
                    confirmation_id=valid_conf.id,
                    delivery_address_snapshot="Home",
                    delivery_lat=12.97,
                    delivery_lng=77.59,
                    subtotal_inr=200,
                    delivery_fee_inr=0,
                    tax_inr=0,
                    grand_total_inr=200,
                    eta_minutes=20,
                    status="PLACED",
                    cancelled_at=datetime.now(timezone.utc),
                )
            )
            await db_session.flush()
    assert "ck_orders_cancelled_at_consistency" in str(exc_cancel2.value)

    # 5. F-16: OrderItem line_total_inr != unit_price_inr * quantity rejected.
    with pytest.raises(IntegrityError) as exc_item_arith:
        async with db_session.begin_nested():
            db_session.add(
                OrderItem(
                    order_id=order_id,
                    dish_id=r001_dish_id,
                    dish_name_snapshot=r001_dish_name,
                    unit_price_inr=200,
                    quantity=3,
                    line_total_inr=500,  # Must be 600!
                    veg_type_snapshot="veg",
                )
            )
            await db_session.flush()
    assert "ck_order_items_line_total_arithmetic" in str(exc_item_arith.value)

    # 6. F-16: Cart.version < 1 rejected.
    cart = (
        await db_session.execute(select(Cart).where(Cart.user_id == user_id))
    ).scalar_one()
    cart_id = cart.id
    with pytest.raises(IntegrityError) as exc_ver:
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE carts SET version = 0 WHERE id = :cid"),
                {"cid": cart_id},
            )
    assert "ck_carts_version_positive" in str(exc_ver.value)

    # 7. F-16: Cart triggers reject inserting item while cart.restaurant_id IS NULL,
    #    inserting a dish from another restaurant, and changing cart.restaurant_id while items exist!
    def _pg_constraint_name(exc_info: pytest.ExceptionInfo[IntegrityError]) -> str | None:
        orig = exc_info.value.orig
        cause = getattr(orig, "__cause__", orig)
        return getattr(cause, "constraint_name", None) or getattr(orig, "constraint_name", None)

    with pytest.raises(IntegrityError) as exc_null_rest:
        async with db_session.begin_nested():
            db_session.add(CartItem(cart_id=cart_id, dish_id=r001_dish_id, quantity=1))
            await db_session.flush()
    assert _pg_constraint_name(exc_null_rest) == "ck_cart_items_restaurant_consistency"
    assert "does not match cart" in str(exc_null_rest.value)

    await db_session.rollback()

    # Populate cart with R001 dish via API, then test cross-restaurant insert & restaurant_id change triggers.
    assert (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": r001_dish_id, "quantity": 1},
            headers=headers,
        )
    ).status_code == 200

    with pytest.raises(IntegrityError) as exc_cross_item:
        async with db_session.begin_nested():
            db_session.add(CartItem(cart_id=cart_id, dish_id=r085_dish_id, quantity=1))
            await db_session.flush()
    assert _pg_constraint_name(exc_cross_item) == "ck_cart_items_restaurant_consistency"
    assert "does not match cart" in str(exc_cross_item.value)

    with pytest.raises(IntegrityError) as exc_change_rest:
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE carts SET restaurant_id = 'R085' WHERE id = :cid"),
                {"cid": cart_id},
            )
    assert _pg_constraint_name(exc_change_rest) == "ck_carts_restaurant_consistency"
    assert "Cannot change cart" in str(exc_change_rest.value)

    with pytest.raises(IntegrityError) as exc_null_change:
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE carts SET restaurant_id = NULL WHERE id = :cid"),
                {"cid": cart_id},
            )
    assert _pg_constraint_name(exc_null_change) == "ck_carts_restaurant_consistency"
    assert "Cannot change cart" in str(exc_null_change.value)
    await db_session.rollback()


async def test_f16_cart_optimistic_version_and_concurrent_restaurant_consistency(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Optional Cart.version optimistic concurrency returns 409 on stale version; concurrent replace_cart races never mix restaurants."""
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    headers = {"Authorization": f"Bearer {token}"}

    r001_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R001", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    r085_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R085", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()

    # 1. Add item -> version becomes 2.
    c1 = (
        await api_client.post(
            "/api/cart/items",
            json={"dish_id": r001_dish.id, "quantity": 1},
            headers=headers,
        )
    ).json()
    v1 = c1["version"]
    assert v1 >= 2

    # 2. Matching expected_version succeeds and increments version; stale expected_version returns 409 CART_VERSION_CONFLICT.
    ok_patch = await api_client.patch(
        f"/api/cart/items/{r001_dish.id}",
        json={"quantity": 2, "expected_version": v1},
        headers=headers,
    )
    assert ok_patch.status_code == 200
    v2 = ok_patch.json()["version"]
    assert v2 == v1 + 1

    stale_patch = await api_client.patch(
        f"/api/cart/items/{r001_dish.id}",
        json={"quantity": 3, "expected_version": v1},
        headers=headers,
    )
    assert stale_patch.status_code == 409
    assert stale_patch.json()["error"]["code"] == "CART_VERSION_CONFLICT"

    stale_delete = await api_client.delete(
        f"/api/cart/items/{r001_dish.id}",
        params={"expected_version": v1},
        headers=headers,
    )
    assert stale_delete.status_code == 409
    assert stale_delete.json()["error"]["code"] == "CART_VERSION_CONFLICT"

    # 3. Concurrent restaurant replacements + additions across R001 and R085 never deadlock or mix restaurants!
    results = await asyncio.gather(
        *[
            api_client.post(
                "/api/cart/items",
                json={
                    "dish_id": r001_dish.id if idx % 2 == 0 else r085_dish.id,
                    "quantity": 1,
                    "replace_cart": True,
                },
                headers=headers,
            )
            for idx in range(8)
        ]
    )
    assert all(r.status_code == 200 for r in results)

    final_cart = (await api_client.get("/api/cart", headers=headers)).json()
    assert final_cart["restaurant_id"] in {"R001", "R085"}
    assert final_cart["item_count"] == 1
    expected_dish = r001_dish.id if final_cart["restaurant_id"] == "R001" else r085_dish.id
    assert final_cart["items"][0]["dish_id"] == expected_dish


async def test_f16_concurrent_different_restaurant_inserts_into_initially_empty_cart(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Concurrent inserts from different restaurants into the same initially empty cart never create a mixed-restaurant cart."""
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    headers = {"Authorization": f"Bearer {token}"}
    me = (await api_client.get("/api/auth/me", headers=headers)).json()
    user_id = uuid.UUID(me["id"])

    r001_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R001", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    r085_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R085", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()

    # Verify cart is initially completely empty.
    initial_cart = (await api_client.get("/api/cart", headers=headers)).json()
    assert initial_cart["restaurant_id"] is None
    assert initial_cart["items"] == []

    # Launch 6 concurrent inserts from R001 and R085 (replace_cart=False) into the empty cart.
    responses = await asyncio.gather(
        *[
            api_client.post(
                "/api/cart/items",
                json={
                    "dish_id": r001_dish.id if idx % 2 == 0 else r085_dish.id,
                    "quantity": 1,
                    "replace_cart": False,
                },
                headers=headers,
            )
            for idx in range(6)
        ]
    )

    ok_responses = [r for r in responses if r.status_code == 200]
    conflict_responses = [r for r in responses if r.status_code == 409]
    assert len(ok_responses) == 3, [r.status_code for r in responses]
    assert len(conflict_responses) == 3, [r.status_code for r in responses]
    assert all(
        r.json()["error"]["code"] == "DIFFERENT_RESTAURANT_IN_CART"
        for r in conflict_responses
    )

    # Verify directly in PostgreSQL that all cart_items belong strictly to carts.restaurant_id.
    db_rows = (
        await db_session.execute(
            select(Cart.restaurant_id, Dish.restaurant_id, CartItem.quantity)
            .select_from(Cart)
            .join(CartItem, CartItem.cart_id == Cart.id)
            .join(Dish, Dish.id == CartItem.dish_id)
            .where(Cart.user_id == user_id)
        )
    ).all()
    assert len(db_rows) == 1
    cart_rest_id, dish_rest_id, total_qty = db_rows[0]
    assert cart_rest_id in {"R001", "R085"}
    assert dish_rest_id == cart_rest_id
    assert total_qty == 3


async def test_f16_two_browser_clients_stale_expected_version_returns_409_conflict(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Two independent browser clients sharing the same cart.version trigger 409 CART_VERSION_CONFLICT for the stale submitter."""
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    headers = {"Authorization": f"Bearer {token}"}

    r001_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R001", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()

    transport_app = api_client._transport.app  # type: ignore[attr-defined]
    async with (
        AsyncClient(
            transport=ASGITransport(app=transport_app),
            base_url="http://browser-tab-a",
            headers=headers,
        ) as browser_a,
        AsyncClient(
            transport=ASGITransport(app=transport_app),
            base_url="http://browser-tab-b",
            headers=headers,
        ) as browser_b,
    ):
        # Seed initial item so both tabs observe the exact same cart.version.
        seed_res = await browser_a.post(
            "/api/cart/items",
            json={"dish_id": r001_dish.id, "quantity": 1},
        )
        assert seed_res.status_code == 200

        cart_a = (await browser_a.get("/api/cart")).json()
        cart_b = (await browser_b.get("/api/cart")).json()
        assert cart_a["version"] == cart_b["version"]
        shared_version = cart_a["version"]

        # 1. Sequential stale check: Tab A updates with shared_version -> 200; Tab B submits same shared_version -> 409.
        res_a = await browser_a.patch(
            f"/api/cart/items/{r001_dish.id}",
            json={"quantity": 2, "expected_version": shared_version},
        )
        assert res_a.status_code == 200
        new_version = res_a.json()["version"]
        assert new_version == shared_version + 1

        res_b = await browser_b.patch(
            f"/api/cart/items/{r001_dish.id}",
            json={"quantity": 4, "expected_version": shared_version},
        )
        assert res_b.status_code == 409
        assert res_b.json()["error"]["code"] == "CART_VERSION_CONFLICT"

        # Cart remains at Tab A's quantity (2), untouched by Tab B's stale request.
        check_cart = (await browser_a.get("/api/cart")).json()
        assert check_cart["version"] == new_version
        assert check_cart["items"][0]["quantity"] == 2

        # 2. Simultaneous race check: both tabs race with the same fresh expected_version -> exactly one 200, one 409.
        race_a, race_b = await asyncio.gather(
            browser_a.patch(
                f"/api/cart/items/{r001_dish.id}",
                json={"quantity": 3, "expected_version": new_version},
            ),
            browser_b.patch(
                f"/api/cart/items/{r001_dish.id}",
                json={"quantity": 5, "expected_version": new_version},
            ),
        )
        statuses = sorted([race_a.status_code, race_b.status_code])
        assert statuses == [200, 409]
        loser = race_a if race_a.status_code == 409 else race_b
        assert loser.json()["error"]["code"] == "CART_VERSION_CONFLICT"


# ==============================================================================
# F-17: Conversation updated_at & Value-Level Telemetry Sanitisation
# ==============================================================================


async def test_f17_conversation_updated_at_and_value_level_secret_sanitisation(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Browse turns advance conversations.updated_at; secrets are scrubbed from values; cart_snapshot_hash never persisted or returned."""
    await seed_dataset(db_session, DATASET_DIR)

    # Unit check on value-level secret scrubbing in sanitize_tool_args.
    leaked_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.signature_part_123"
    scrubbed = sanitize_tool_args(
        {
            "query": f"Bearer {leaked_jwt} AIzaSySecretKey1234567890abcdef",
            "reason": "postgresql+asyncpg://twiggy:super_secret_pw@db:5432/app",
            "cart_snapshot_hash": "deadbeef" * 8,
            "nested": {"note": "sk-proj-secret1234567890abcd"},
        }
    )
    scrubbed_json = json.dumps(scrubbed)
    assert leaked_jwt not in scrubbed_json
    assert "AIzaSySecretKey1234567890abcdef" not in scrubbed_json
    assert "super_secret_pw" not in scrubbed_json
    assert "sk-proj-secret1234567890abcd" not in scrubbed_json
    assert scrubbed["cart_snapshot_hash"] == "[REDACTED]"

    # Integration check: browse-only turn in older Conv 1 advances updated_at above Conv 2,
    # and preview_order tool message never stores or returns cart_snapshot_hash.
    veg_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R001", Dish.veg_type == "veg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()

    mock = MockLLMProvider(
        responses=[
            # Turn in Conv 1: browse-only search_restaurants with secret string in query!
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        id="tc_f17_search",
                        name="search_restaurants",
                        arguments={
                            "city": "Bengaluru",
                            "query": "dosa AIzaSyLeakedTestKey1234567890",
                        },
                    ),
                ),
                finish_reason="tool_calls",
                usage=LLMUsage(input_tokens=20, output_tokens=10),
            ),
            LLMResponse(
                text="Checked dosa places in Bengaluru.",
                tool_calls=(),
                finish_reason="stop",
                usage=LLMUsage(input_tokens=30, output_tokens=10),
            ),
            # Turn in Conv 1: preview_order (to verify zero cart_snapshot_hash in persisted DB & API).
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(id="tc_f17_prev", name="preview_order", arguments={}),
                ),
                finish_reason="tool_calls",
                usage=LLMUsage(input_tokens=20, output_tokens=10),
            ),
            LLMResponse(
                text="Here is your preview.",
                tool_calls=(),
                finish_reason="stop",
                usage=LLMUsage(input_tokens=30, output_tokens=10),
            ),
        ]
    )

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        llm_provider="mock",
        log_level="WARNING",
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        app.state.llm_provider = mock
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            token = await _mint_eval_token(client, diet="veg", city="Bengaluru")
            headers = {"Authorization": f"Bearer {token}"}

            conv1 = (await client.post("/api/conversations", headers=headers)).json()
            await asyncio.sleep(0.05)
            conv2 = (await client.post("/api/conversations", headers=headers)).json()

            # Initially conv2 is newest.
            list_before = (await client.get("/api/conversations", headers=headers)).json()[
                "conversations"
            ]
            assert list_before[0]["id"] == conv2["id"]
            old_updated_at = conv1["updated_at"]

            await asyncio.sleep(0.05)
            # Send browse-only turn in older conv1 -> conv1.updated_at MUST advance and move to top!
            r1 = await client.post(
                "/api/chat/stream",
                json={"conversation_id": conv1["id"], "message": "Show me dosa options"},
                headers=headers,
            )
            assert r1.status_code == 200

            list_after = (await client.get("/api/conversations", headers=headers)).json()[
                "conversations"
            ]
            assert list_after[0]["id"] == conv1["id"]
            assert list_after[0]["updated_at"] > old_updated_at

            # Verify secret in tool args was scrubbed in PostgreSQL tool_audit_logs & conversation_messages!
            audit_rows = (
                await db_session.execute(
                    select(ToolAuditLog).where(
                        ToolAuditLog.conversation_id == uuid.UUID(conv1["id"])
                    )
                )
            ).scalars().all()
            assert len(audit_rows) >= 1
            for row in audit_rows:
                assert "AIzaSyLeakedTestKey1234567890" not in json.dumps(row.args_redacted)

            # Add dish and run preview_order turn -> verify cart_snapshot_hash never stored or returned.
            assert (
                await client.post(
                    "/api/cart/items",
                    json={
                        "dish_id": veg_dish.id,
                        "quantity": 1,
                        "conversation_id": conv1["id"],
                    },
                    headers=headers,
                )
            ).status_code == 200
            r2 = await client.post(
                "/api/chat/stream",
                json={"conversation_id": conv1["id"], "message": "Preview my order"},
                headers=headers,
            )
            assert r2.status_code == 200

            msg_rows = (
                await db_session.execute(
                    select(ConversationMessage).where(
                        ConversationMessage.conversation_id == uuid.UUID(conv1["id"])
                    )
                )
            ).scalars().all()
            for msg in msg_rows:
                assert "cart_snapshot_hash" not in msg.content
                assert "AIzaSyLeakedTestKey1234567890" not in json.dumps(
                    msg.message_metadata
                )

            api_msgs = await client.get(
                f"/api/conversations/{conv1['id']}/messages", headers=headers
            )
            assert api_msgs.status_code == 200
            assert "cart_snapshot_hash" not in api_msgs.text
            assert "AIzaSyLeakedTestKey1234567890" not in api_msgs.text


# ==============================================================================
# F-20: Consolidated MCP Query Count, Indexes & Enlarged Catalogue EXPLAIN ANALYZE
# ==============================================================================


async def test_f20_mcp_consolidated_auth_query_count(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """MCP tools/call with X-Twiggy-Conversation-Id executes only 1 SELECT users query (zero duplicate user or separate conversation auth query)."""
    await seed_dataset(db_session, DATASET_DIR)
    token = await _mint_eval_token(api_client, diet="veg", city="Bengaluru")
    headers = {"Authorization": f"Bearer {token}"}
    conv_id = (await api_client.post("/api/conversations", headers=headers)).json()["id"]

    transport_app = api_client._transport.app  # type: ignore[attr-defined]
    sync_engine = transport_app.state.engine.sync_engine

    # 1. Measure a single stateless HTTP POST /mcp tools/call request directly:
    #    must execute strictly 1 consolidated SELECT users query (auth + revocation + conversation)
    #    and ZERO duplicate SELECT users queries inside the MCP tool handler.
    single_call_sql: list[str] = []

    def _record_single(_conn: Any, _cursor: Any, stmt: str, *_args: Any) -> None:
        single_call_sql.append(" ".join(stmt.split()))

    event.listen(sync_engine, "before_cursor_execute", _record_single)
    try:
        rpc_res = await api_client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "X-Twiggy-Conversation-Id": conv_id,
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "search_restaurants",
                    "arguments": {"city": "Bengaluru", "cuisine": "South Indian"},
                },
            },
        )
    finally:
        event.remove(sync_engine, "before_cursor_execute", _record_single)

    assert rpc_res.status_code == 200
    single_user_selects = [
        s for s in single_call_sql if "FROM users" in s and s.startswith("SELECT")
    ]
    assert len(single_user_selects) == 1, (
        f"Expected strictly 1 SELECT users per POST /mcp tools/call, got {len(single_user_selects)}: {single_user_selects}"
    )
    assert "LEFT OUTER JOIN conversations" in single_user_selects[0]
    assert "LEFT OUTER JOIN revoked_tokens" in single_user_selects[0]

    # 2. Also verify via full official MCP SDK ClientSession that ZERO un-consolidated
    #    duplicate SELECT users queries occur inside server.py handlers.
    async with AsyncClient(
        transport=ASGITransport(app=transport_app),
        base_url="http://mcp-test",
        headers={
            "Authorization": f"Bearer {token}",
            "X-Twiggy-Conversation-Id": conv_id,
        },
    ) as http_client:
        async with streamable_http_client(
            "http://mcp-test/mcp",
            http_client=http_client,
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as mcp_session:
                await mcp_session.initialize()

                sdk_sql: list[str] = []

                def _record_sdk(_conn: Any, _cursor: Any, stmt: str, *_args: Any) -> None:
                    sdk_sql.append(" ".join(stmt.split()))

                event.listen(sync_engine, "before_cursor_execute", _record_sdk)
                try:
                    result = await mcp_session.call_tool(
                        "search_restaurants", {"city": "Bengaluru", "cuisine": "South Indian"}
                    )
                finally:
                    event.remove(sync_engine, "before_cursor_execute", _record_sdk)

                assert not result.isError

    sdk_user_selects = [s for s in sdk_sql if "FROM users" in s and s.startswith("SELECT")]
    assert len(sdk_user_selects) >= 1
    assert all(
        "LEFT OUTER JOIN revoked_tokens" in s and "LEFT OUTER JOIN conversations" in s
        for s in sdk_user_selects
    ), f"Found redundant un-consolidated SELECT users query: {sdk_user_selects}"


async def test_f20_postgresql_indexes_and_explain_analyze_enlarged_catalogue(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
) -> None:
    """Verify all 6 Wave 3B indexes exist and PostgreSQL uses lower(cuisine) and trigram indexes on an enlarged 4,000-restaurant catalogue."""
    expected_indexes = {
        "ix_restaurants_city_open_lower_cuisine",
        "ix_restaurants_description_trgm",
        "ix_restaurants_cuisine_trgm",
        "ix_conversations_user_updated",
        "ix_order_confirmations_status_expires",
        "ix_users_eval_created_at",
    }
    rows = (
        await db_session.execute(
            text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
        )
    ).scalars().all()
    assert expected_indexes.issubset(set(rows))

    # Populate a realistically enlarged 4,000-restaurant catalogue in the isolated test DB
    # so PostgreSQL's cost-based planner chooses index scans over sequential scans.
    cuisines = [
        "South Indian",
        "North Indian",
        "Chinese",
        "Italian",
        "Mughlai",
        "Thai",
        "Mexican",
        "Continental",
        "Biryani",
        "Seafood",
        "Bengali",
        "Rajasthani",
        "Punjabi",
        "Kerala",
        "Japanese",
        "Mediterranean",
        "Lebanese",
        "Tibetan",
        "Korean",
        "Chettinad",
    ]
    cities = ["Bengaluru", "Chennai", "Delhi", "Hyderabad", "Mumbai", "Pune"]
    bulk_rows = [
        {
            "id": f"X{idx:05d}",
            "name": f"Scale Bistro {idx}",
            "city": cities[idx % len(cities)],
            "cuisine": cuisines[idx % len(cuisines)] if idx != 5000 else "Hyderabadi Royal",
            "description": (
                "Rare signature artisanal saffron truffle biryani specialty house"
                if idx == 5000
                else (
                    f"Neighborhood kitchen serving freshly prepared daily meals batch {idx} "
                    f"with local spices and family recipes across {cities[idx % len(cities)]}"
                )
            ),
            "lat": 12.97,
            "lng": 77.59,
            "rating": Decimal("4.3"),
            "open_hours": "10:00-23:00",
            "is_open": (idx % 10 != 0),
            "price_band": 2,
        }
        for idx in range(1, 10001)
    ]
    await db_session.execute(Restaurant.__table__.insert(), bulk_rows)
    await db_session.commit()

    # Flush GIN fastupdate pending lists (steady-state after autovacuum) and update planner stats.
    async with db_engine.connect() as conn:
        await conn.execute(text("SELECT gin_clean_pending_list('ix_restaurants_description_trgm')"))
        await conn.execute(text("SELECT gin_clean_pending_list('ix_restaurants_cuisine_trgm')"))
        await conn.execute(text("ANALYZE restaurants"))
        await conn.commit()

        # 1. Verify functional index ix_restaurants_city_open_lower_cuisine is chosen.
        plan_cuisine = (
            await conn.execute(
                text(
                    "EXPLAIN (ANALYZE, FORMAT JSON) "
                    "SELECT id FROM restaurants "
                    "WHERE city = 'Delhi' AND is_open = true AND lower(cuisine) = 'hyderabadi royal'"
                )
            )
        ).scalar_one()
        plan_cuisine_str = json.dumps(plan_cuisine)
        assert "ix_restaurants_city_open_lower_cuisine" in plan_cuisine_str, plan_cuisine_str

        # 2. Verify GIN trigram index ix_restaurants_description_trgm is chosen for ILIKE.
        plan_desc = (
            await conn.execute(
                text(
                    "EXPLAIN (ANALYZE, FORMAT JSON) "
                    "SELECT id FROM restaurants "
                    "WHERE description ILIKE '%saffron truffle%'"
                )
            )
        ).scalar_one()
        plan_desc_str = json.dumps(plan_desc)
        assert "ix_restaurants_description_trgm" in plan_desc_str, plan_desc_str

        # 3. Verify GIN trigram index ix_restaurants_cuisine_trgm is chosen for cuisine ILIKE.
        plan_cui_trgm = (
            await conn.execute(
                text(
                    "EXPLAIN (ANALYZE, FORMAT JSON) "
                    "SELECT id FROM restaurants "
                    "WHERE cuisine ILIKE '%hyderabadi%'"
                )
            )
        ).scalar_one()
        plan_cui_trgm_str = json.dumps(plan_cui_trgm)
        assert "ix_restaurants_cuisine_trgm" in plan_cui_trgm_str, plan_cui_trgm_str
