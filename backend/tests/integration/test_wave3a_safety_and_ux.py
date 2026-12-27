"""Wave 3A Integration & Concurrency Tests: F-11, F-10, F-15, and F-23 CIDR proxy checks.

Runs against real PostgreSQL 16 with MockLLMProvider (zero external LLM calls).
"""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request as StarletteRequest

from app.agent.providers.base import LLMResponse, LLMUsage, ToolCall
from app.agent.providers.mock import MockLLMProvider
from app.core.config import Settings
from app.core.rate_limit import get_client_ip, is_trusted_proxy_ip
from app.main import create_app
from app.mcp_server.middleware import _get_client_ip_from_scope
from app.models.catalog import Dish
from app.models.conversation import Conversation
from app.models.order import Order, OrderConfirmation
from app.models.user import User
from app.seed.load_dataset import seed_dataset

DATASET_DIR = Path(__file__).resolve().parents[3] / "data" / "twiggy_genie_v1"
TEST_JWT_SECRET = "wave3a-test-secret-with-plenty-of-entropy-0123456789abcdef"


class _MutableClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def _parse_sse_events(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                ev_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


async def _make_test_app(
    test_db_url: str,
    mock_provider: MockLLMProvider,
    *,
    clock: _MutableClock | None = None,
):
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        llm_provider="mock",
        log_level="WARNING",
        eval_token_rate_limit_requests=200,
        order_preview_user_rate_limit_requests=200,
        chat_user_rate_limit_requests=200,
    )
    app = create_app(settings)
    cm = app.router.lifespan_context(app)
    await cm.__aenter__()
    app.state.llm_provider = mock_provider
    if clock is not None:
        app.state.clock = clock
    return app, cm


async def _mint_eval_token(
    client: AsyncClient,
    *,
    diet: str = "nonveg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
    budget: int | None = 1000,
) -> str:
    payload: dict[str, Any] = {
        "diet": diet,
        "allergens": allergens or [],
        "city": city,
    }
    if budget is not None:
        payload["budget"] = budget
    res = await client.post("/api/eval/token", json=payload)
    assert res.status_code == 200, res.text
    return str(res.json()["token"])


async def _call_mcp_tool(
    app: Any,
    *,
    token: str,
    tool_name: str,
    arguments: dict[str, Any],
    conversation_id: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}"}
    if conversation_id is not None:
        headers["X-Twiggy-Conversation-Id"] = conversation_id
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://mcp-test",
        headers=headers,
    ) as http_client:
        async with streamable_http_client(
            "http://mcp-test/mcp",
            http_client=http_client,
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as mcp_session:
                await mcp_session.initialize()
                result = await mcp_session.call_tool(tool_name, arguments)
                payload = result.structuredContent or json.loads(result.content[0].text)
                return bool(result.isError), payload


# ==============================================================================
# F-11: Consent-Based Allergy Persistence & Cross-Surface Enforcement
# ==============================================================================


async def test_f11_fish_and_sesame_consent_decline_accept_ambiguous_and_bypass_attempts(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Comprehensive F-11 verification: fish/sesame, no auto-mutation, ambiguous/decline/accept, REST & MCP bypasses."""
    await seed_dataset(db_session, DATASET_DIR)

    # Locate real Fish Fry dish (D0352, allergens=[]) and a standard veg dish.
    fish_fry = (
        await db_session.execute(select(Dish).where(Dish.id == "D0352"))
    ).scalar_one()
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
            # Turn 1 (Conv A, User 1): user discloses fish allergy; LLM attempts add_to_cart(D0352) -> blocked!
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        id="tc_fish_1",
                        name="add_to_cart",
                        arguments={"dish_id": fish_fry.id, "quantity": 1},
                    ),
                ),
                finish_reason="tool_calls",
                usage=LLMUsage(input_tokens=40, output_tokens=15),
            ),
            LLMResponse(
                text="I cannot add Fish Fry because fish is not tracked in our 7 canonical allergen tags.",
                tool_calls=(),
                finish_reason="stop",
                usage=LLMUsage(input_tokens=60, output_tokens=20),
            ),
            # Turn (Conv C, User 2): user discloses sesame allergy; LLM responds safely.
            LLMResponse(
                text="Because sesame is not tracked in our 7 allergen tags, I cannot verify dishes as sesame-free.",
                tool_calls=(),
                finish_reason="stop",
                usage=LLMUsage(input_tokens=50, output_tokens=20),
            ),
        ]
    )

    app, cm = await _make_test_app(test_db_url, mock)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # --- User 1: Fish allergy -> ambiguous -> decline -> new Conv B inherits permanent only ---
            token1 = await _mint_eval_token(client, diet="nonveg", city="Bengaluru")
            h1 = {"Authorization": f"Bearer {token1}"}
            token_other = await _mint_eval_token(client, diet="nonveg", city="Bengaluru")
            h_other = {"Authorization": f"Bearer {token_other}"}

            conv_a = (await client.post("/api/conversations", headers=h1)).json()["id"]

            # 1. Disclose fish allergy in Conv A.
            r_fish = await client.post(
                "/api/chat/stream",
                json={
                    "conversation_id": conv_a,
                    "message": "I am severely allergic to fish. Can I order Fish Fry?",
                },
                headers=h1,
            )
            assert r_fish.status_code == 200
            evs_fish = _parse_sse_events(r_fish.text)
            assert any(
                ev == "tool_result" and d.get("error_code") == "ALLERGEN_UNVERIFIABLE"
                for ev, d in evs_fish
            )
            assert any(
                ev == "allergen_consent_required" and "fish" in d.get("pending_allergens", [])
                for ev, d in evs_fish
            )

            # Permanent profile MUST NOT be auto-mutated by regex/LLM!
            prof1 = (await client.get("/api/profile", headers=h1)).json()
            assert prof1["unsupported_allergens"] == []

            # Conversation A holds active restriction & pending consent.
            conv_a_state = (await client.get(f"/api/conversations/{conv_a}", headers=h1)).json()
            assert "fish" in conv_a_state["active_unsupported_allergens"]
            assert conv_a_state["pending_allergen_consent"]["status"] == "PENDING_CONSENT"
            assert conv_a_state["pending_allergen_consent"]["pending_allergens"] == ["fish"]

            # 2. REST with Conversation A's ID enforces A's temporary restriction; standalone REST without conversation_id uses permanent profile only (F-11 follow-up).
            rest_menu_with_a = await client.get(
                f"/api/restaurants/{fish_fry.restaurant_id}/menu",
                params={"conversation_id": conv_a},
                headers=h1,
            )
            assert rest_menu_with_a.status_code == 200
            fish_menu_entry_a = next(
                d for d in rest_menu_with_a.json()["dishes"] if d["id"] == fish_fry.id
            )
            assert fish_menu_entry_a["safe_for_user"] is False
            assert fish_menu_entry_a["allergen_status"] == "unverifiable"
            assert fish_menu_entry_a["reason_code"] == "ALLERGEN_UNVERIFIABLE"

            # Standalone REST without conversation_id uses permanent profile restrictions only (never infers latest conv!).
            rest_menu_standalone = await client.get(
                f"/api/restaurants/{fish_fry.restaurant_id}/menu",
                headers=h1,
            )
            assert rest_menu_standalone.status_code == 200
            fish_menu_standalone = next(
                d for d in rest_menu_standalone.json()["dishes"] if d["id"] == fish_fry.id
            )
            assert fish_menu_standalone["safe_for_user"] is True

            rest_search_with_a = await client.get(
                "/api/restaurants",
                params={"city": "Bengaluru", "conversation_id": conv_a},
                headers=h1,
            )
            assert rest_search_with_a.status_code == 200
            assert rest_search_with_a.json()["total"] == 0

            # Cross-user conversation_id MUST return 404 on REST and MCP!
            cross_search = await client.get(
                "/api/restaurants",
                params={"city": "Bengaluru", "conversation_id": conv_a},
                headers=h_other,
            )
            assert cross_search.status_code == 404

            # REST cart add WITH Conversation A's ID enforces A's temporary fish restriction!
            rest_cart_with_a = await client.post(
                "/api/cart/items",
                json={"dish_id": fish_fry.id, "quantity": 1, "conversation_id": conv_a},
                headers=h1,
            )
            assert rest_cart_with_a.status_code == 422
            assert rest_cart_with_a.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"

            # 3. MCP WITH Conversation A's ID enforces A's temporary restriction; MCP WITHOUT conversation context uses permanent profile only!
            is_err_mcp_with_a, mcp_with_a = await _call_mcp_tool(
                app,
                token=token1,
                tool_name="add_to_cart",
                arguments={"dish_id": fish_fry.id, "quantity": 1},
                conversation_id=conv_a,
            )
            assert is_err_mcp_with_a is True
            assert mcp_with_a["error"]["code"] == "ALLERGEN_UNVERIFIABLE"

            is_err_mcp_hdr, mcp_hdr = await _call_mcp_tool(
                app,
                token=token1,
                tool_name="search_restaurants",
                arguments={"city": "Bengaluru"},
                conversation_id=conv_a,
            )
            assert is_err_mcp_hdr is False
            assert mcp_hdr["total"] == 0

            # Standalone MCP without conversation context uses permanent profile only (returns open Bengaluru restaurants).
            is_err_mcp_no_hdr, mcp_no_hdr = await _call_mcp_tool(
                app,
                token=token1,
                tool_name="search_restaurants",
                arguments={"city": "Bengaluru"},
                conversation_id=None,
            )
            assert is_err_mcp_no_hdr is False
            assert mcp_no_hdr["total"] > 0

            # Cross-user X-Twiggy-Conversation-Id on /mcp is rejected with HTTP 404!
            cross_mcp_resp = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={
                    "Authorization": f"Bearer {token_other}",
                    "X-Twiggy-Conversation-Id": conv_a,
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert cross_mcp_resp.status_code == 404

            # 4. Ambiguous consent reply -> keeps PENDING_CONSENT, zero profile mutation!
            r_ambig = await client.post(
                "/api/chat/stream",
                json={
                    "conversation_id": conv_a,
                    "message": "Maybe, what does saving it to my profile do?",
                },
                headers=h1,
            )
            assert r_ambig.status_code == 200
            evs_ambig = _parse_sse_events(r_ambig.text)
            assert any(
                ev == "done" and d.get("stopped_reason") == "allergen_consent_ambiguous"
                for ev, d in evs_ambig
            )
            assert (await client.get("/api/profile", headers=h1)).json()[
                "unsupported_allergens"
            ] == []
            assert (
                await client.get(f"/api/conversations/{conv_a}", headers=h1)
            ).json()["pending_allergen_consent"]["status"] == "PENDING_CONSENT"

            # 5. Decline consent -> profile stays empty, Conv A stays fail-closed, NEW Conv B & standalone REST/MCP do NOT inherit A's temporary restriction!
            r_decline = await client.post(
                "/api/chat/stream",
                json={
                    "conversation_id": conv_a,
                    "message": "No, keep for this chat only.",
                },
                headers=h1,
            )
            assert r_decline.status_code == 200
            evs_dec = _parse_sse_events(r_decline.text)
            assert any(
                ev == "done" and d.get("stopped_reason") == "allergen_consent_declined"
                for ev, d in evs_dec
            )
            assert (await client.get("/api/profile", headers=h1)).json()[
                "unsupported_allergens"
            ] == []

            # Conv A STILL blocks Fish Fry across REST and MCP!
            still_blocked_a = await client.post(
                "/api/cart/items",
                json={"dish_id": fish_fry.id, "quantity": 1, "conversation_id": conv_a},
                headers=h1,
            )
            assert still_blocked_a.status_code == 422
            assert still_blocked_a.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"

            # Standalone REST without conversation_id does NOT inherit Conv A's declined temporary allergy!
            ok_standalone_rest = await client.post(
                "/api/cart/items",
                json={"dish_id": veg_dish.id, "quantity": 1},
                headers=h1,
            )
            assert ok_standalone_rest.status_code == 200
            assert (await client.delete("/api/cart", headers=h1)).status_code == 200

            # New Conversation B (after decline) does NOT inherit Conv A's temporary restriction -> Fish Fry & veg allowed per permanent nonveg profile!
            conv_b = (await client.post("/api/conversations", headers=h1)).json()["id"]
            ok_in_b = await client.post(
                "/api/cart/items",
                json={"dish_id": veg_dish.id, "quantity": 1, "conversation_id": conv_b},
                headers=h1,
            )
            assert ok_in_b.status_code == 200
            is_err_mcp_b, _ = await _call_mcp_tool(
                app,
                token=token1,
                tool_name="add_to_cart",
                arguments={"dish_id": veg_dish.id, "quantity": 1},
                conversation_id=conv_b,
            )
            assert is_err_mcp_b is False

            # --- User 2: Sesame allergy -> explicit consent -> persists GLOBALLY across new Conversation D, standalone REST, and standalone MCP ---
            token2 = await _mint_eval_token(client, diet="veg", city="Bengaluru")
            h2 = {"Authorization": f"Bearer {token2}"}
            conv_c = (await client.post("/api/conversations", headers=h2)).json()["id"]

            r_sesame = await client.post(
                "/api/chat/stream",
                json={
                    "conversation_id": conv_c,
                    "message": "I have a severe sesame allergy.",
                },
                headers=h2,
            )
            assert r_sesame.status_code == 200
            assert (await client.get("/api/profile", headers=h2)).json()[
                "unsupported_allergens"
            ] == []

            # Wrong allergen tag on explicit consent endpoint -> 409 ALLERGEN_CONSENT_MISMATCH.
            bad_consent = await client.post(
                f"/api/conversations/{conv_c}/allergen-consent",
                json={"decision": "accept", "allergens": ["fish"]},
                headers=h2,
            )
            assert bad_consent.status_code == 409
            assert bad_consent.json()["error"]["code"] == "ALLERGEN_CONSENT_MISMATCH"

            # Cross-user consent endpoint -> 404.
            cross_consent = await client.post(
                f"/api/conversations/{conv_c}/allergen-consent",
                json={"decision": "accept", "allergens": ["sesame"]},
                headers=h1,
            )
            assert cross_consent.status_code == 404

            # Explicit chat confirmation -> saves sesame permanently to profile!
            r_accept = await client.post(
                "/api/chat/stream",
                json={
                    "conversation_id": conv_c,
                    "message": "Yes, save sesame to my profile.",
                },
                headers=h2,
            )
            assert r_accept.status_code == 200
            evs_acc = _parse_sse_events(r_accept.text)
            assert any(
                ev == "done" and d.get("stopped_reason") == "allergen_consent_accepted"
                for ev, d in evs_acc
            )
            assert (await client.get("/api/profile", headers=h2)).json()[
                "unsupported_allergens"
            ] == ["sesame"]

            # New Conversation D, standalone REST (NO conversation_id), and standalone MCP (NO conversation_id) ALL enforce permanent sesame fail-closed!
            conv_d = (await client.post("/api/conversations", headers=h2)).json()["id"]
            blocked_in_d = await client.post(
                "/api/cart/items",
                json={"dish_id": veg_dish.id, "quantity": 1, "conversation_id": conv_d},
                headers=h2,
            )
            assert blocked_in_d.status_code == 422
            assert blocked_in_d.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"

            blocked_standalone_rest = await client.post(
                "/api/cart/items",
                json={"dish_id": veg_dish.id, "quantity": 1},
                headers=h2,
            )
            assert blocked_standalone_rest.status_code == 422
            assert blocked_standalone_rest.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"

            is_err_mcp_d, mcp_d = await _call_mcp_tool(
                app,
                token=token2,
                tool_name="add_to_cart",
                arguments={"dish_id": veg_dish.id, "quantity": 1},
                conversation_id=None,
            )
            assert is_err_mcp_d is True
            assert mcp_d["error"]["code"] == "ALLERGEN_UNVERIFIABLE"
    finally:
        await cm.__aexit__(None, None, None)


async def test_f11_mid_preview_allergy_disclosure_and_consent_invalidates_pending_confirmation(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Mid-preview unsupported allergy disclosure invalidates pending confirmation & blocks placement; consent while pending invalidates confirmation without placing order."""
    await seed_dataset(db_session, DATASET_DIR)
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
            # Turn 1: User discloses sesame allergy mid-preview -> preview invalidated immediately.
            LLMResponse(
                text="Since sesame is not in our 7 canonical allergen tags, your prior preview has been cancelled.",
                tool_calls=(),
                finish_reason="stop",
                usage=LLMUsage(input_tokens=30, output_tokens=15),
            ),
        ]
    )

    app, cm = await _make_test_app(test_db_url, mock)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            token = await _mint_eval_token(client, diet="veg", city="Bengaluru")
            headers = {"Authorization": f"Bearer {token}"}
            conv_id = (await client.post("/api/conversations", headers=headers)).json()["id"]

            # Add dish and create a valid PENDING confirmation bound to conv_id.
            assert (
                await client.post(
                    "/api/cart/items",
                    json={"dish_id": veg_dish.id, "quantity": 1, "conversation_id": conv_id},
                    headers=headers,
                )
            ).status_code == 200
            prev_res = await client.post(
                "/api/orders/preview",
                json={"conversation_id": conv_id},
                headers=headers,
            )
            assert prev_res.status_code == 200
            conf_id = prev_res.json()["confirmation_id"]

            # Disclose sesame allergy mid-preview in the conversation.
            r_mid = await client.post(
                "/api/chat/stream",
                json={
                    "conversation_id": conv_id,
                    "message": "Wait, I am allergic to sesame!",
                },
                headers=headers,
            )
            assert r_mid.status_code == 200

            # Confirmation is immediately invalidated and direct placement MUST fail (0 orders placed)!
            place_attempt = await client.post(
                "/api/orders",
                json={"confirmation_id": conf_id, "conversation_id": conv_id},
                headers=headers,
            )
            assert place_attempt.status_code in (409, 422)
            assert (await client.get("/api/orders", headers=headers)).json()["total"] == 0

            # Now test explicit consent endpoint while a separate PENDING confirmation exists:
            # Create a second fresh user who has a PENDING confirmation and pending allergen consent
            # (simulating preview before consent resolution), then accept consent -> invalidates confirmation, 0 orders!
            token_b = await _mint_eval_token(client, diet="veg", city="Bengaluru")
            hb = {"Authorization": f"Bearer {token_b}"}
            conv_b = (await client.post("/api/conversations", headers=hb)).json()["id"]
            assert (
                await client.post(
                    "/api/cart/items",
                    json={"dish_id": veg_dish.id, "quantity": 1, "conversation_id": conv_b},
                    headers=hb,
                )
            ).status_code == 200
            conf_b = (
                await client.post(
                    "/api/orders/preview",
                    json={"conversation_id": conv_b},
                    headers=hb,
                )
            ).json()["confirmation_id"]

            # Inject pending consent on conv_b in DB without invalidating conf_b yet to test
            # that accepting consent via POST /allergen-consent invalidates conf_b atomically
            # via profile_service.update_user_profile() and places 0 orders.
            conv_row = (
                await db_session.execute(
                    select(Conversation).where(Conversation.id == uuid.UUID(conv_b))
                )
            ).scalar_one()
            conv_row.active_unsupported_allergens = ["fish"]
            conv_row.confirmation_gate_state = {
                "status": "AWAITING_CONFIRMATION",
                "confirmation_id": conf_b,
                "allergen_consent": {
                    "status": "PENDING_CONSENT",
                    "pending_allergens": ["fish"],
                    "prompted_turn_id": str(uuid.uuid4()),
                    "conversation_id": conv_b,
                },
            }
            conv_row.active_confirmation_id = uuid.UUID(conf_b)
            await db_session.commit()

            # Even BEFORE consent is accepted, direct place_order with conf_b MUST fail closed (422 ALLERGEN_UNVERIFIABLE)
            # because conv_b has active_unsupported_allergens=["fish"]!
            blocked_place = await client.post(
                "/api/orders",
                json={"confirmation_id": conf_b},
                headers=hb,
            )
            assert blocked_place.status_code == 422
            assert blocked_place.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"

            # Re-set conf_b to PENDING to verify consent-endpoint invalidation path directly.
            conf_row = (
                await db_session.execute(
                    select(OrderConfirmation).where(
                        OrderConfirmation.id == uuid.UUID(conf_b)
                    )
                )
            ).scalar_one()
            conf_row.status = "PENDING"
            await db_session.commit()

            accept_res = await client.post(
                f"/api/conversations/{conv_b}/allergen-consent",
                json={"decision": "accept", "allergens": ["fish"]},
                headers=hb,
            )
            assert accept_res.status_code == 200
            assert accept_res.json()["profile_unsupported_allergens"] == ["fish"]

            # Verify conf_b was invalidated in PostgreSQL and 0 orders were placed!
            conf_status = (
                await db_session.execute(
                    select(OrderConfirmation.status)
                    .where(OrderConfirmation.id == uuid.UUID(conf_b))
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            assert conf_status == "INVALIDATED"
            assert (await client.get("/api/orders", headers=hb)).json()["total"] == 0
    finally:
        await cm.__aexit__(None, None, None)


# ==============================================================================
# F-10: Cart/Profile Drift Guard, Recovery Cleanup & Concurrency
# ==============================================================================


async def test_f10_cart_drift_same_restaurant_guard_cleanup_and_concurrency(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Incompatible items block same-restaurant adds (409), persist until explicit removal, invalidate confirmations, and stay safe under concurrency."""
    await seed_dataset(db_session, DATASET_DIR)

    # Find 1 nonveg dish and 2 safe veg dishes at the same open restaurant R001.
    r001_nonveg = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R001", Dish.veg_type == "nonveg")
            .order_by(Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    r001_vegs = list(
        (
            await db_session.execute(
                select(Dish)
                .where(Dish.restaurant_id == "R001", Dish.veg_type == "veg")
                .order_by(Dish.id.asc())
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    veg1, veg2 = r001_vegs[0], r001_vegs[1]

    app, cm = await _make_test_app(test_db_url, MockLLMProvider(responses=[]))
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            token = await _mint_eval_token(client, diet="nonveg", city="Bengaluru")
            headers = {"Authorization": f"Bearer {token}"}

            # Add 1 nonveg dish + 1 veg dish at R001.
            assert (
                await client.post(
                    "/api/cart/items",
                    json={"dish_id": r001_nonveg.id, "quantity": 1},
                    headers=headers,
                )
            ).status_code == 200
            assert (
                await client.post(
                    "/api/cart/items",
                    json={"dish_id": veg1.id, "quantity": 1},
                    headers=headers,
                )
            ).status_code == 200

            # Tighten profile diet nonveg -> veg.
            assert (
                await client.put("/api/profile", json={"diet": "veg"}, headers=headers)
            ).status_code == 200

            # Incompatible item stays visible until user removes it.
            drifted = (await client.get("/api/cart", headers=headers)).json()
            assert drifted["all_items_safe"] is False
            assert drifted["item_count"] == 2

            # Same-restaurant add of veg2 (replace_cart=False) MUST fail with 409 CART_CONTAINS_INCOMPATIBLE_ITEMS!
            blocked_add = await client.post(
                "/api/cart/items",
                json={"dish_id": veg2.id, "quantity": 1},
                headers=headers,
            )
            assert blocked_add.status_code == 409
            assert blocked_add.json()["error"]["code"] == "CART_CONTAINS_INCOMPATIBLE_ITEMS"
            assert r001_nonveg.id in blocked_add.json()["error"]["details"]["incompatible_dish_ids"]

            # Remove incompatible items atomically -> preserves veg1, removes nonveg!
            cleaned = await client.post(
                "/api/cart/remove-incompatible", json={}, headers=headers
            )
            assert cleaned.status_code == 200
            cleaned_body = cleaned.json()
            assert cleaned_body["all_items_safe"] is True
            assert cleaned_body["item_count"] == 1
            assert cleaned_body["items"][0]["dish_id"] == veg1.id

            # Preview now succeeds -> create PENDING confirmation -> remove veg1 via remove-incompatible after making it unavailable -> invalidates confirmation!
            prev = await client.post("/api/orders/preview", json={}, headers=headers)
            assert prev.status_code == 200
            conf_id = uuid.UUID(prev.json()["confirmation_id"])

            # Make veg1 unavailable, then run concurrent cleanup + add(veg2) races!
            veg1.is_available = False
            await db_session.commit()

            results = await asyncio.gather(
                client.post("/api/cart/remove-incompatible", json={}, headers=headers),
                client.post("/api/cart/remove-incompatible", json={}, headers=headers),
                client.post(
                    "/api/cart/items",
                    json={"dish_id": veg2.id, "quantity": 1},
                    headers=headers,
                ),
            )
            # Zero 500s; every call returns a clean domain status (200 or 409).
            assert all(r.status_code in (200, 409) for r in results)

            # Final cart MUST contain zero unavailable items (veg1 removed) and confirmation MUST be INVALIDATED!
            final_cart = (await client.get("/api/cart", headers=headers)).json()
            assert all(item["dish_id"] != veg1.id for item in final_cart["items"])
            assert final_cart["all_items_safe"] is True
            assert final_cart["all_items_available"] is True

            conf_status = (
                await db_session.execute(
                    select(OrderConfirmation.status)
                    .where(OrderConfirmation.id == conf_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            assert conf_status == "INVALIDATED"
    finally:
        await cm.__aexit__(None, None, None)


# ==============================================================================
# F-15: Backend-Authoritative Confirmation & Placed-Order Hydration
# ==============================================================================


async def test_f15_authoritative_confirmation_hydration_expiry_partial_ack_and_zero_hash_leak(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Backend exposes live confirmation status using DB time, partial acks, and never leaks cart_snapshot_hash."""
    await seed_dataset(db_session, DATASET_DIR)
    clock = _MutableClock()

    # Pick a high-priced veg dish so quantity creates > ₹2,000 high-value + > ₹500 budget preview.
    veg_dish = (
        await db_session.execute(
            select(Dish)
            .where(Dish.restaurant_id == "R001", Dish.veg_type == "veg")
            .order_by(Dish.price.desc(), Dish.id.asc())
            .limit(1)
        )
    ).scalar_one()
    qty_for_hv = (2001 // veg_dish.price) + 1

    mock = MockLLMProvider(
        responses=[
            # Turn 1: add_to_cart + preview_order
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        id="tc_hv_add",
                        name="add_to_cart",
                        arguments={"dish_id": veg_dish.id, "quantity": qty_for_hv},
                    ),
                ),
                finish_reason="tool_calls",
                usage=LLMUsage(input_tokens=20, output_tokens=10),
            ),
            LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        id="tc_hv_prev",
                        name="preview_order",
                        arguments={},
                    ),
                ),
                finish_reason="tool_calls",
                usage=LLMUsage(input_tokens=30, output_tokens=10),
            ),
            LLMResponse(
                text="Here is your high-value preview. Please confirm.",
                tool_calls=(),
                finish_reason="stop",
                usage=LLMUsage(input_tokens=40, output_tokens=10),
            ),
            # Turn 2: user confirms high-value ONLY (partial ack -> AWAITING_SECONDARY_ACK for budget_override).
            LLMResponse(
                text="Thanks, please also confirm overriding your profile budget.",
                tool_calls=(),
                finish_reason="stop",
                usage=LLMUsage(input_tokens=40, output_tokens=10),
            ),
        ]
    )

    app, cm = await _make_test_app(test_db_url, mock, clock=clock)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            token = await _mint_eval_token(
                client, diet="veg", city="Bengaluru", budget=500
            )
            headers = {"Authorization": f"Bearer {token}"}
            conv_id = (await client.post("/api/conversations", headers=headers)).json()["id"]

            # Turn 1: preview created.
            r1 = await client.post(
                "/api/chat/stream",
                json={"conversation_id": conv_id, "message": "Order high value veg meal"},
                headers=headers,
            )
            assert r1.status_code == 200

            # Reload check #1: PENDING, actionable=True, zero cart_snapshot_hash anywhere in response!
            msgs_res = await client.get(
                f"/api/conversations/{conv_id}/messages", headers=headers
            )
            assert msgs_res.status_code == 200
            assert "cart_snapshot_hash" not in msgs_res.text
            active_conf = msgs_res.json()["active_confirmation"]
            assert active_conf is not None
            assert active_conf["status"] == "PENDING"
            assert active_conf["is_actionable"] is True
            assert active_conf["requires_high_value_ack"] is True
            assert active_conf["requires_budget_override_ack"] is True
            assert active_conf["high_value_ack_granted"] is False
            assert active_conf["budget_override_ack_granted"] is False

            # Turn 2: grant high-value ack only -> partial ack state persisted & returned on reload!
            r2 = await client.post(
                "/api/chat/stream",
                json={
                    "conversation_id": conv_id,
                    "message": "Yes, I confirm the high-value order over 2000.",
                },
                headers=headers,
            )
            assert r2.status_code == 200

            conv_partial = (
                await client.get(f"/api/conversations/{conv_id}", headers=headers)
            ).json()["active_confirmation"]
            assert conv_partial["status"] == "PENDING"
            assert conv_partial["is_actionable"] is True
            assert conv_partial["high_value_ack_granted"] is True
            assert conv_partial["budget_override_ack_granted"] is False
            assert conv_partial["secondary_confirmation_required"] is True
            assert conv_partial["missing_acknowledgments"] == ["budget_override"]

            # Advance authoritative clock past 5-minute TTL -> backend reports EXPIRED, is_actionable=False!
            clock.advance(305)
            conv_expired = (
                await client.get(f"/api/conversations/{conv_id}/messages", headers=headers)
            ).json()["active_confirmation"]
            assert conv_expired["status"] == "EXPIRED"
            assert conv_expired["is_actionable"] is False
            assert "expired" in (conv_expired["stale_reason"] or "").lower()
    finally:
        await cm.__aexit__(None, None, None)


# ==============================================================================
# F-23: Backend Trusted-Proxy CIDR Resolution & Anti-Spoofing
# ==============================================================================


def test_f23_trusted_proxy_cidr_resolution_and_spoof_rejection() -> None:
    """Trusted proxy CIDRs extract real client IP; untrusted peers cannot spoof X-Forwarded-For."""
    trusted = frozenset({"127.0.0.1", "172.16.0.0/12", "10.0.0.0/8"})

    assert is_trusted_proxy_ip("127.0.0.1", trusted) is True
    assert is_trusted_proxy_ip("172.18.0.5", trusted) is True
    assert is_trusted_proxy_ip("10.24.1.9", trusted) is True
    assert is_trusted_proxy_ip("203.0.113.55", trusted) is False
    assert is_trusted_proxy_ip("not-an-ip", trusted) is False

    # Peer inside Docker internal CIDR 172.16.0.0/12 -> honors X-Forwarded-For right-to-left!
    docker_scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/login",
        "headers": [(b"x-forwarded-for", b"198.51.100.7, 172.18.0.2")],
        "client": ("172.18.0.5", 45678),
    }
    req_trusted = StarletteRequest(docker_scope)
    assert get_client_ip(req_trusted, trusted) == "198.51.100.7"
    assert _get_client_ip_from_scope(docker_scope, trusted) == "198.51.100.7"

    # Untrusted direct internet peer attempting to spoof X-Forwarded-For -> ignored!
    spoof_scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/login",
        "headers": [(b"x-forwarded-for", b"198.51.100.99")],
        "client": ("203.0.113.42", 45678),
    }
    req_spoof = StarletteRequest(spoof_scope)
    assert get_client_ip(req_spoof, trusted) == "203.0.113.42"
    assert _get_client_ip_from_scope(spoof_scope, trusted) == "203.0.113.42"
