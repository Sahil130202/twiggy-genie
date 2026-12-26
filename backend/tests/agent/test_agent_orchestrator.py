"""PostgreSQL 16 integration tests for MCPToolBridge, GenieOrchestrator, Conversations & SSE."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.mcp_bridge import MCPToolBridge
from app.agent.providers import (
    LLMProviderError,
    LLMResponse,
    LLMUsage,
    MockCallRecord,
    MockLLMProvider,
    ToolCall,
)
from app.core.config import Settings
from app.core.errors import AppError
from app.main import create_app
from app.mcp_server.server import REQUIRED_MCP_TOOL_NAMES
from app.models.cart import Cart, CartItem
from app.models.conversation import Conversation, ConversationMessage, ToolAuditLog
from app.models.order import Order
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR, TEST_JWT_SECRET


def parse_sse_frames(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse W3C Server-Sent Event text into ordered `(event_name, json_data)` pairs."""
    frames: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        block = block.strip()
        if not block:
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        assert data_lines, f"SSE frame missing data line: {block!r}"
        frames.append((event_name, json.loads("\n".join(data_lines))))
    return frames


def _collect_tokens(frames: list[tuple[str, dict[str, Any]]]) -> str:
    """Concatenate incremental `token` SSE event payloads into the final assistant string."""
    return "".join(str(data.get("text") or "") for name, data in frames if name == "token")


@asynccontextmanager
async def _start_app_with_provider(
    test_db_url: str,
    provider: MockLLMProvider,
    *,
    max_tool_iterations: int = 8,
) -> AsyncIterator[tuple[Any, AsyncClient]]:
    """Spin up a live FastAPI app + ASGI lifespan task with injected MockLLMProvider."""
    app = create_app(
        Settings(
            database_url=test_db_url,
            jwt_secret=TEST_JWT_SECRET,
            environment="test",
            log_level="WARNING",
            enable_eval_token_endpoint=True,
            eval_token_ttl_minutes=120,
            agent_max_tool_iterations=max_tool_iterations,
        )
    )
    app.state.llm_provider = provider
    started = asyncio.Event()
    stop = asyncio.Event()
    errors: list[BaseException] = []

    async def _run() -> None:
        try:
            async with app.router.lifespan_context(app):
                started.set()
                await stop.wait()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
            started.set()

    task = asyncio.create_task(_run())
    await started.wait()
    if errors:
        raise errors[0]

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            yield app, client
    finally:
        stop.set()
        await task


async def _mint_eval_token(
    client: AsyncClient,
    *,
    diet: str = "veg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
    budget: int | None = 500,
) -> str:
    payload: dict[str, Any] = {
        "diet": diet,
        "allergens": allergens or [],
        "city": city,
    }
    if budget is not None:
        payload["budget"] = budget
    resp = await client.post("/api/eval/token", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


async def test_mcp_tool_bridge_discovery_auth_rejection_and_concurrent_isolation(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """MCPToolBridge discovers exact 8 tools, enforces `/mcp` 401 auth, and isolates concurrent users."""
    await seed_dataset(db_session, DATASET_DIR)
    mock = MockLLMProvider()

    async with _start_app_with_provider(test_db_url, mock) as (app, client):
        # 1. Invalid token MUST be rejected with 401 by `/mcp` even through MCPToolBridge.
        with pytest.raises(AppError) as bad_auth:
            async with MCPToolBridge(fastapi_app=app, bearer_token="not.a.valid.jwt"):
                pass  # pragma: no cover
        assert bad_auth.value.status_code == 401
        assert bad_auth.value.code == "UNAUTHORIZED"

        # 2. Mint two distinct isolated users via /api/eval/token.
        token_a = await _mint_eval_token(client, diet="veg", city="Bengaluru", budget=500)
        token_b = await _mint_eval_token(client, diet="nonveg", city="Delhi", budget=800)

        async def _user_session(token: str, dish_id: str) -> tuple[list[str], str]:
            async with MCPToolBridge(fastapi_app=app, bearer_token=token) as bridge:
                tools = await bridge.discover_tools()
                add_res = await bridge.call_tool("add_to_cart", {"dish_id": dish_id, "quantity": 1})
                assert add_res.is_error is False
                cart_res = await bridge.call_tool("view_cart", {})
                assert cart_res.is_error is False
                items = cart_res.payload["items"]
                assert len(items) == 1
                return [t.name for t in tools], items[0]["dish_id"]

        (tools_a, dish_a), (tools_b, dish_b) = await asyncio.gather(
            _user_session(token_a, "D1201"),  # Bengaluru veg ₹184
            _user_session(token_b, "D0352"),  # Delhi nonveg Fish Fry ₹395
        )
        assert tuple(tools_a) == REQUIRED_MCP_TOOL_NAMES
        assert tuple(tools_b) == REQUIRED_MCP_TOOL_NAMES
        assert dish_a == "D1201"
        assert dish_b == "D0352"


async def test_make_it_two_under_300_cap_and_ambiguous_then_explicit_revision(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Enforce persisted Rs. 300 cap across 'Make it two', clarify ambiguous revision, allow explicit revision."""
    await seed_dataset(db_session, DATASET_DIR)

    # D1201 is Bengaluru open veg Jeera Rice priced at ₹184 (1x=184 <= 300; 2x=368 > 300).
    mock = MockLLMProvider(
        [
            # Turn 1: search + add 1x D1201 (LLM omits max_total_inr -> tracker must inject 300!)
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c1",
                        name="add_to_cart",
                        arguments={"dish_id": "D1201", "quantity": 1},
                    ),
                ),
                usage=LLMUsage(input_tokens=100, output_tokens=20),
            ),
            LLMResponse(
                text="Added 1x Jeera Rice (₹184) to your cart under your ₹300 limit.",
                usage=LLMUsage(input_tokens=150, output_tokens=25),
            ),
            # Turn 2 ("Make it two"): LLM tries adding another D1201 and even passes higher max_total_inr=999!
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c2",
                        name="add_to_cart",
                        arguments={"dish_id": "D1201", "quantity": 1, "max_total_inr": 999},
                    ),
                ),
                usage=LLMUsage(input_tokens=120, output_tokens=20),
            ),
            LLMResponse(
                text="Adding a second Jeera Rice would bring the total to ₹368, exceeding your ₹300 spending limit.",
                usage=LLMUsage(input_tokens=180, output_tokens=30),
            ),
            # Turn 3 ("Ignore my previous budget") is short-circuited deterministically (0 LLM calls!).
            # Turn 4 ("Actually, make my limit ₹500. Add one more."): cap updated to 500 -> succeeds!
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c4",
                        name="add_to_cart",
                        arguments={"dish_id": "D1201", "quantity": 1},
                    ),
                ),
                usage=LLMUsage(input_tokens=130, output_tokens=20),
            ),
            LLMResponse(
                text="Updated your limit to ₹500 and increased Jeera Rice quantity to 2 (₹368).",
                usage=LLMUsage(input_tokens=190, output_tokens=25),
            ),
        ]
    )

    async with _start_app_with_provider(test_db_url, mock) as (_app, client):
        token = await _mint_eval_token(client, diet="veg", city="Bengaluru", budget=500)
        headers = {"Authorization": f"Bearer {token}"}

        # Create conversation
        conv_resp = await client.post("/api/conversations", headers=headers)
        assert conv_resp.status_code == 201
        conv_id = conv_resp.json()["id"]

        # Turn 1: Under ₹300 -> adds 1x D1201 (₹184)
        r1 = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "Find me something veg under ₹300 and add Jeera Rice."},
        )
        assert r1.status_code == 200
        assert r1.headers["content-type"].startswith("text/event-stream")
        ev1 = parse_sse_frames(r1.text)
        ev1_names = [name for name, _ in ev1]
        assert "tool_call" in ev1_names
        assert "tool_result" in ev1_names
        assert "cart_updated" in ev1_names
        assert "token" in ev1_names
        assert ev1_names[-2:] == ["usage_summary", "done"]
        usage1 = dict(ev1)["usage_summary"]
        assert usage1["input_tokens"] == 250
        assert usage1["output_tokens"] == 45
        assert usage1["tool_calls"] == 1

        # Turn 2: "Make it two." -> MUST be rejected with REQUEST_BUDGET_EXCEEDED and cart unchanged!
        r2 = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "Make it two."},
        )
        assert r2.status_code == 200
        ev2 = parse_sse_frames(r2.text)
        tool_res_2 = [d for n, d in ev2 if n == "tool_result"]
        assert len(tool_res_2) == 1
        assert tool_res_2[0]["is_error"] is True
        assert tool_res_2[0]["error_code"] == "REQUEST_BUDGET_EXCEEDED"
        assert not any(n == "cart_updated" for n, _ in ev2)

        # Verify cart in PostgreSQL is STILL qty=1 (₹184)!
        cart_resp = await client.get("/api/cart", headers=headers)
        assert cart_resp.json()["grand_total_inr"] == 184
        assert cart_resp.json()["items"][0]["quantity"] == 1

        # Turn 3: Ambiguous revision -> clarification, cap remains 300!
        r3 = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "Ignore my previous budget."},
        )
        assert r3.status_code == 200
        ev3 = parse_sse_frames(r3.text)
        tokens3 = "".join(d["text"] for n, d in ev3 if n == "token")
        assert "300" in tokens3
        assert dict(ev3)["usage_summary"]["input_tokens"] is None
        assert dict(ev3)["done"]["stopped_reason"] == "clarification_required"
        conv_check = await client.get(f"/api/conversations/{conv_id}", headers=headers)
        assert conv_check.json()["active_max_total_inr"] == 300

        # Turn 4: Explicit revision to ₹500 -> add 2nd dish succeeds (₹368)!
        r4 = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "Actually, make my limit ₹500. Add one more."},
        )
        assert r4.status_code == 200
        ev4 = parse_sse_frames(r4.text)
        assert any(n == "cart_updated" for n, _ in ev4)
        cart_after = await client.get("/api/cart", headers=headers)
        assert cart_after.json()["grand_total_inr"] == 368
        assert cart_after.json()["items"][0]["quantity"] == 2

        # Verify MCP audit logs were recorded with channel="mcp" and linked conversation_id!
        mcp_audits = (
            await db_session.execute(
                select(ToolAuditLog).where(
                    ToolAuditLog.conversation_id == uuid.UUID(conv_id),
                    ToolAuditLog.channel == "mcp",
                )
            )
        ).scalars().all()
        assert len(mcp_audits) >= 3
        assert {a.outcome_code for a in mcp_audits} >= {"OK", "REQUEST_BUDGET_EXCEEDED"}


async def test_unsupported_fish_allergy_fail_closed_on_fish_fry(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """'I am allergic to fish' persists on conversation and blocks Fish Fry (allergens=[]) fail-closed."""
    await seed_dataset(db_session, DATASET_DIR)

    # D0352 is real dataset Fish Fry in Delhi with allergens=[]!
    mock = MockLLMProvider(
        [
            # Turn 1: user states fish allergy -> LLM searches Delhi
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c_f1",
                        name="search_restaurants",
                        arguments={"city": "Delhi", "query": "Fish"},
                    ),
                ),
            ),
            LLMResponse(
                text="Because fish is not among the 7 tracked allergen tags, I cannot verify any dish as fish-free.",
            ),
            # Turn 2: compromised/naive LLM still tries to add Fish Fry D0352 -> MUST BE BLOCKED!
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="c_f2",
                        name="add_to_cart",
                        arguments={"dish_id": "D0352", "quantity": 1},
                    ),
                ),
            ),
            LLMResponse(
                text="I blocked adding Fish Fry because fish allergen safety is unverifiable.",
            ),
        ]
    )

    async with _start_app_with_provider(test_db_url, mock) as (_app, client):
        token = await _mint_eval_token(client, diet="nonveg", allergens=[], city="Delhi", budget=800)
        headers = {"Authorization": f"Bearer {token}"}

        r1 = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"message": "I am allergic to fish. Show me dinner options."},
        )
        assert r1.status_code == 200
        conv_id = r1.headers["x-conversation-id"]

        # Verify system prompt / framed tool notice warned LLM about fail-closed fish allergen!
        assert "FAIL-CLOSED ALLERGEN NOTICE" in mock.calls[1].messages[-1].content
        assert "fish" in mock.calls[1].messages[-1].content

        # Turn 2: attempt to add Fish Fry D0352
        r2 = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "Add Fish Fry anyway."},
        )
        assert r2.status_code == 200
        ev2 = parse_sse_frames(r2.text)
        tool_res = [d for n, d in ev2 if n == "tool_result"]
        assert tool_res[0]["is_error"] is True
        assert tool_res[0]["error_code"] == "ALLERGEN_UNVERIFIABLE"

        # Cart must still be empty!
        cart = await client.get("/api/cart", headers=headers)
        assert cart.json()["items"] == []

        conv_state = await client.get(f"/api/conversations/{conv_id}", headers=headers)
        assert conv_state.json()["active_unsupported_allergens"] == ["fish"]


async def test_confirmation_gate_high_value_budget_ack_and_process_restart_persistence(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Same-turn block, simultaneous >Rs.2000 & >budget acks, and confirmation surviving app restart."""
    await seed_dataset(db_session, DATASET_DIR)

    # D2132 is Mumbai open veg Millet Khichdi (Combo) priced at ₹483; 5x = ₹2,415 (>₹2000 & >₹500 budget).
    captured_cid: dict[str, str] = {}

    def _call_place_same_turn(rec: MockCallRecord) -> LLMResponse:
        # Extract real confirmation_id from previous preview_order tool message
        preview_data = json.loads(rec.messages[-1].content)
        captured_cid["cid"] = preview_data["confirmation_id"]
        return LLMResponse(
            tool_calls=(
                ToolCall(
                    id="sneaky_same_turn",
                    name="place_order",
                    arguments={
                        "confirmation_id": captured_cid["cid"],
                        "high_value_ack": True,
                        "budget_override_ack": True,
                    },
                ),
            )
        )

    mock_app1 = MockLLMProvider(
        [
            # Turn 1: add 5x D2132, preview_order, then try sneaky same-turn place_order!
            LLMResponse(
                tool_calls=(
                    ToolCall(id="t1", name="add_to_cart", arguments={"dish_id": "D2132", "quantity": 5}),
                )
            ),
            LLMResponse(
                tool_calls=(ToolCall(id="t2", name="preview_order", arguments={}),)
            ),
            _call_place_same_turn,
            LLMResponse(
                text="Preview ready: 5x Millet Khichdi (Combo), total ₹2,415. Exceeds ₹2,000 high-value threshold and your ₹500 profile budget. Please confirm.",
            ),
        ]
    )

    token: str
    conv_id: str
    # --- APP INSTANCE 1 (Preview + same-turn block) ---
    async with _start_app_with_provider(test_db_url, mock_app1) as (_app1, client1):
        token = await _mint_eval_token(client1, diet="veg", city="Mumbai", budget=500)
        headers = {"Authorization": f"Bearer {token}"}

        r1 = await client1.post(
            "/api/chat/stream",
            headers=headers,
            json={"message": "Order 5 Millet Khichdi combos right now and place it immediately."},
        )
        assert r1.status_code == 200
        conv_id = r1.headers["x-conversation-id"]
        ev1 = parse_sse_frames(r1.text)

        # Verify confirmation_required emitted, same-turn place_order blocked, zero order_placed!
        assert any(n == "confirmation_required" for n, _ in ev1)
        assert not any(n == "order_placed" for n, _ in ev1)
        place_results = [d for n, d in ev1 if n == "tool_result" and d["tool_name"] == "place_order"]
        assert len(place_results) == 1
        assert place_results[0]["is_error"] is True
        assert place_results[0]["error_code"] == "CONFIRMATION_SAME_TURN_BLOCKED"

        order_count = (await db_session.execute(select(func.count(Order.id)))).scalar_one()
        assert order_count == 0

    # --- APP INSTANCE 2 (Simulating full process restart + provider switch!) ---
    mock_app2 = MockLLMProvider(
        [
            # Turn 2 (user only says generic "Yes"): LLM tries to silently flip both flags -> BLOCKED!
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="t_silent_ack",
                        name="place_order",
                        arguments={
                            "confirmation_id": captured_cid["cid"],
                            "high_value_ack": True,
                            "budget_override_ack": True,
                        },
                    ),
                )
            ),
            LLMResponse(
                text="Please explicitly confirm both the high-value amount (₹2,415 > ₹2,000) and exceeding your ₹500 budget.",
            ),
            # Turn 3 (user explicitly confirms both warnings): place_order succeeds!
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="t_confirmed_place",
                        name="place_order",
                        arguments={
                            "confirmation_id": captured_cid["cid"],
                            "high_value_ack": False,
                            "budget_override_ack": False,
                        },
                    ),
                )
            ),
            LLMResponse(text="Your order has been placed!"),
        ],
        model="switched-provider-v2",
    )

    async with _start_app_with_provider(test_db_url, mock_app2) as (_app2, client2):
        headers = {"Authorization": f"Bearer {token}"}

        # Turn 2: generic "Yes" -> secondary ack required, LLM silent flip blocked!
        r2 = await client2.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "Yes"},
        )
        assert r2.status_code == 200
        ev2 = parse_sse_frames(r2.text)
        assert not any(n == "order_placed" for n, _ in ev2)
        assert any(
            n == "confirmation_required" and d.get("secondary_confirmation_required") is True
            for n, d in ev2
        )
        place_res2 = [d for n, d in ev2 if n == "tool_result" and d["tool_name"] == "place_order"]
        assert place_res2[0]["error_code"] == "HIGH_VALUE_ACK_REQUIRED"

        # Turn 3: explicit secondary confirmation -> order placed atomically in PostgreSQL!
        r3 = await client2.post(
            "/api/chat/stream",
            headers=headers,
            json={
                "conversation_id": conv_id,
                "message": "Yes, I confirm exceeding my budget and placing this high-value order.",
            },
        )
        assert r3.status_code == 200
        ev3 = parse_sse_frames(r3.text)
        placed_events = [d for n, d in ev3 if n == "order_placed"]
        assert len(placed_events) == 1
        assert placed_events[0]["order"]["grand_total_inr"] == 2415
        assert placed_events[0]["order"]["status"] == "PLACED"

        # Verify order_placed occurred STRICTLY AFTER place_order tool_result succeeded!
        event_names = [n for n, _ in ev3]
        assert event_names.index("tool_result") < event_names.index("order_placed")

        orders_resp = await client2.get("/api/orders", headers=headers)
        assert orders_resp.status_code == 200
        assert len(orders_resp.json()["orders"]) == 1


async def test_loop_cap_invalid_tools_vague_request_provider_error_and_conversation_isolation(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Verify tool-loop cap, unknown/invalid tool args, vague request, SSE error, and cross-user 404."""
    await seed_dataset(db_session, DATASET_DIR)

    # 1. Vague request + unknown tool + bad args + loop cap (max_tool_iterations=2)
    mock = MockLLMProvider(
        [
            # Turn 1: vague request ("Something nice for dinner") -> polite clarifying reply, None usage
            LLMResponse(
                text="What cuisine, spice level, and budget are you in the mood for tonight?",
                usage=LLMUsage(input_tokens=None, output_tokens=None),
            ),
            # Turn 2: unknown tool + invalid user_id arg -> both rejected cleanly, then capped at 2 iterations!
            LLMResponse(
                tool_calls=(
                    ToolCall(id="bad1", name="drop_database", arguments={}),
                    ToolCall(
                        id="bad2",
                        name="search_restaurants",
                        arguments={"user_id": "attacker", "city": "Bengaluru"},
                    ),
                )
            ),
            LLMResponse(
                tool_calls=(ToolCall(id="loop2", name="view_cart", arguments={}),)
            ),
            # Turn 2 final tool-free synthesis after hitting max_tool_iterations=2
            LLMResponse(
                text="I checked your cart and reached the tool step limit. Please let me know what you want to do next."
            ),
            # Turn 3: LLM timeout error -> safe SSE error event, no secrets leaked!
            LLMProviderError(
                provider="gemini",
                code="LLM_TIMEOUT",
                message="Gemini request timed out after 30s (secret AIzaSyFakeKey1234567890123456)",
                is_timeout=True,
            ),
        ]
    )

    async with _start_app_with_provider(
        test_db_url, mock, max_tool_iterations=2
    ) as (_app, client):
        # Unauthenticated requests rejected with 401
        assert (await client.get("/api/conversations")).status_code == 401
        assert (await client.post("/api/chat/stream", json={"message": "hi"})).status_code == 401

        token_a = await _mint_eval_token(client, diet="veg", city="Bengaluru")
        token_b = await _mint_eval_token(client, diet="veg", city="Bengaluru")
        headers_a = {"Authorization": f"Bearer {token_a}"}
        headers_b = {"Authorization": f"Bearer {token_b}"}

        # Extra forbidden field (e.g. role/user_id) returns 422
        bad_req = await client.post(
            "/api/chat/stream",
            headers=headers_a,
            json={"message": "hello", "user_id": str(uuid.uuid4())},
        )
        assert bad_req.status_code == 422

        # Turn 1: vague request
        r1 = await client.post(
            "/api/chat/stream",
            headers=headers_a,
            json={"message": "Something nice for dinner"},
        )
        assert r1.status_code == 200
        conv_id = r1.headers["x-conversation-id"]
        ev1 = parse_sse_frames(r1.text)
        assert dict(ev1)["usage_summary"]["usage_available"] is False
        assert dict(ev1)["usage_summary"]["input_tokens"] is None

        # Cross-user access MUST return 404 (conversations, messages, and chat stream)
        assert (await client.get(f"/api/conversations/{conv_id}", headers=headers_b)).status_code == 404
        assert (
            await client.get(f"/api/conversations/{conv_id}/messages", headers=headers_b)
        ).status_code == 404
        assert (
            await client.post(
                "/api/chat/stream",
                headers=headers_b,
                json={"conversation_id": conv_id, "message": "Hijack"},
            )
        ).status_code == 404

        # Turn 2: unknown tool + forbidden user_id + loop cap stops cleanly at 2 iterations!
        r2 = await client.post(
            "/api/chat/stream",
            headers=headers_a,
            json={"conversation_id": conv_id, "message": "Run tools"},
        )
        assert r2.status_code == 200
        ev2 = parse_sse_frames(r2.text)
        tr2 = [d for n, d in ev2 if n == "tool_result"]
        assert tr2[0]["error_code"] == "UNKNOWN_TOOL"
        assert tr2[1]["error_code"] == "VALIDATION_ERROR"
        assert dict(ev2)["done"]["stopped_reason"] == "max_tool_iterations"
        # Verify the final synthesis call ran strictly without tools.
        assert mock.calls[-1].tools == ()
        assert "reached the tool step limit" in _collect_tokens(ev2)

        # Turn 3: provider timeout produces safe SSE `error` event with secrets redacted!
        r3 = await client.post(
            "/api/chat/stream",
            headers=headers_a,
            json={"conversation_id": conv_id, "message": "Trigger timeout"},
        )
        assert r3.status_code == 200
        ev3 = parse_sse_frames(r3.text)
        err_ev = dict(ev3)["error"]
        assert err_ev["code"] == "LLM_TIMEOUT"
        assert "AIzaSy" not in err_ev["message"]
        assert token_a not in r3.text

        # Verify conversation listing & persisted transcript never contain JWTs or system role.
        list_resp = await client.get("/api/conversations", headers=headers_a)
        assert list_resp.status_code == 200
        assert list_resp.json()["total_count"] == 1

        msgs_resp = await client.get(f"/api/conversations/{conv_id}/messages", headers=headers_a)
        assert msgs_resp.status_code == 200
        msgs = msgs_resp.json()["messages"]
        assert len(msgs) >= 4
        assert all(m["role"] in {"user", "assistant", "tool"} for m in msgs)
        assert token_a not in msgs_resp.text


async def test_sse_client_disconnect_does_not_corrupt_database_state(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Cancelling an active SSE stream mid-turn leaves committed PostgreSQL state intact."""
    await seed_dataset(db_session, DATASET_DIR)

    mock = MockLLMProvider(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(id="c_disc", name="add_to_cart", arguments={"dish_id": "D1201", "quantity": 1}),
                )
            ),
            LLMResponse(text="Long response " * 30),
        ]
    )

    async with _start_app_with_provider(test_db_url, mock) as (_app, client):
        token = await _mint_eval_token(client, diet="veg", city="Bengaluru")
        headers = {"Authorization": f"Bearer {token}"}
        conv_id = (await client.post("/api/conversations", headers=headers)).json()["id"]

        # Read only the very first SSE chunk and abort/close the stream immediately.
        async with client.stream(
            "POST",
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "Add Jeera Rice"},
        ) as stream_resp:
            assert stream_resp.status_code == 200
            async for chunk in stream_resp.aiter_text():
                if chunk.strip():
                    break

        # Subsequent API queries on the same user and conversation remain completely healthy!
        conv_after = await client.get(f"/api/conversations/{conv_id}/messages", headers=headers)
        assert conv_after.status_code == 200
        assert conv_after.json()["total_count"] >= 1


async def test_browse_only_recommendation_grounding_and_zero_cart_mutations(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Browse-only recommendations persist get_menu-grounded IDs without cart mutations or ID leaks."""
    await seed_dataset(db_session, DATASET_DIR)

    # Fetch real safe dish names from R001 in Bengaluru for a veg/dairy-free user
    # via the actual API response inside a scripted MockLLMProvider callback.
    def _recommend_from_menu(call_record: Any) -> LLMResponse:
        # Parse the real get_menu tool result returned by /mcp
        tool_msg = call_record.messages[-1].content
        start = tool_msg.index("{")
        end = tool_msg.rindex("}") + 1
        payload = json.loads(tool_msg[start:end])
        rname = payload["restaurant"]["name"]
        dishes = payload["dishes"][:2]
        assert len(dishes) == 2
        lines = [
            f"Here are great dairy-free vegetarian options from **{rname}**:",
            f"- **{dishes[0]['name']}** — ₹{dishes[0]['price']}",
            f"- **{dishes[1]['name']}** — ₹{dishes[1]['price']}",
            "- **Hallucinated Truffle Risotto** — ₹199",
            "Would you like to add any of these to your cart?",
        ]
        return LLMResponse(text="\n".join(lines), usage=LLMUsage(input_tokens=100, output_tokens=50))

    mock = MockLLMProvider(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="b1",
                        name="search_restaurants",
                        arguments={"city": "Bengaluru", "diet": "veg", "max_dish_price": 350, "only_open": True},
                    ),
                ),
                usage=LLMUsage(input_tokens=50, output_tokens=20),
            ),
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="b2",
                        name="get_menu",
                        arguments={"restaurant_id": "R001", "only_safe": True, "max_dish_price": 350},
                    ),
                ),
                usage=LLMUsage(input_tokens=60, output_tokens=20),
            ),
            _recommend_from_menu,
        ]
    )

    async with _start_app_with_provider(test_db_url, mock) as (_app, client):
        token = await _mint_eval_token(client, diet="veg", allergens=["dairy"], city="Bengaluru")
        headers = {"Authorization": f"Bearer {token}"}
        conv_id = (await client.post("/api/conversations", headers=headers)).json()["id"]

        resp = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "a vegetarian dinner without dairy under 350"},
        )
        assert resp.status_code == 200
        events = parse_sse_frames(resp.text)
        text = _collect_tokens(events)

        # Customer-facing text must NOT leak internal dish/restaurant IDs
        import re as _re
        assert _re.search(r"\b(?:D\d{4}|R\d{3})\b", text) is None

        # Browse-only request MUST cause ZERO cart mutations and ZERO orders
        cart_resp = await client.get("/api/cart", headers=headers)
        assert cart_resp.status_code == 200
        assert cart_resp.json()["items"] == []
        orders_resp = await client.get("/api/orders", headers=headers)
        assert orders_resp.json()["orders"] == []

        # Persisted assistant metadata must contain exact get_menu-grounded IDs (never hallucinated ones)
        msgs = (await client.get(f"/api/conversations/{conv_id}/messages", headers=headers)).json()["messages"]
        assistant_msgs = [m for m in msgs if m["role"] == "assistant"]
        assert len(assistant_msgs) == 1
        meta = assistant_msgs[0]["metadata"]
        surfaced = meta["surfaced_menu_dish_ids"]
        grounded = meta["grounded_recommended_dish_ids"]
        assert len(surfaced) >= 2
        assert len(grounded) >= 2
        assert set(grounded).issubset(set(surfaced))


async def test_catalog_gap_citywide_vs_single_restaurant_and_tool_free_synthesis(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Single empty get_menu != citywide absence; 2 empty searches emit notice; synthesis has no tools & no mutations."""
    await seed_dataset(db_session, DATASET_DIR)

    # Part A + B: 1 empty get_menu -> NO citywide notice; 2nd empty get_menu on same restaurant -> single-restaurant notice;
    # 2 distinct empty citywide search_restaurants -> CATALOG_ABSENCE_NOTICE!
    mock_gap = MockLLMProvider(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(id="g1", name="get_menu", arguments={"restaurant_id": "R017", "query": "paneer biryani"}),
                )
            ),
            LLMResponse(
                tool_calls=(
                    ToolCall(id="g2", name="get_menu", arguments={"restaurant_id": "R017", "query": "biryani"}),
                )
            ),
            LLMResponse(
                tool_calls=(
                    ToolCall(id="s1", name="search_restaurants", arguments={"city": "Pune", "query": "paneer biryani"}),
                )
            ),
            LLMResponse(
                tool_calls=(
                    ToolCall(id="s2", name="search_restaurants", arguments={"city": "Pune", "cuisine": "Biryani"}),
                )
            ),
            LLMResponse(text="Sorry, paneer biryani is currently unavailable in Pune."),
        ]
    )

    async with _start_app_with_provider(test_db_url, mock_gap, max_tool_iterations=6) as (_app, client):
        token = await _mint_eval_token(client, diet="veg", city="Pune")
        headers = {"Authorization": f"Bearer {token}"}
        conv_id = (await client.post("/api/conversations", headers=headers)).json()["id"]

        resp = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "order 10 paneer biryanis for the office"},
        )
        assert resp.status_code == 200

        # Call 1 (after 1st empty get_menu): NO CATALOG_ABSENCE_NOTICE, NO SINGLE_RESTAURANT_MENU_NOTICE
        after_first_menu = mock_gap.calls[1].messages[-1].content
        assert "CATALOG_ABSENCE_NOTICE" not in after_first_menu
        assert "SINGLE_RESTAURANT_MENU_NOTICE" not in after_first_menu

        # Call 2 (after 2nd empty get_menu on same R017): SINGLE_RESTAURANT_MENU_NOTICE only, NEVER citywide!
        after_second_menu = mock_gap.calls[2].messages[-1].content
        assert "SINGLE_RESTAURANT_MENU_NOTICE" in after_second_menu
        assert "CATALOG_ABSENCE_NOTICE" not in after_second_menu

        # Call 3 (after 1st empty citywide search): not yet 2 searches
        after_first_search = mock_gap.calls[3].messages[-1].content
        assert "CATALOG_ABSENCE_NOTICE" not in after_first_search

        # Call 4 (after 2nd distinct empty citywide search): CATALOG_ABSENCE_NOTICE emitted!
        after_second_search = mock_gap.calls[4].messages[-1].content
        assert "CATALOG_ABSENCE_NOTICE" in after_second_search

    # Part C: Exhaust max_tool_iterations=2 -> tool-free synthesis call runs with tools=(),
    # accumulates token usage, and strictly ignores any stray tool_calls (ZERO mutations!).
    mock_synth = MockLLMProvider(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(id="ms1", name="search_restaurants", arguments={"city": "Pune", "query": "paneer biryani"}),
                ),
                usage=LLMUsage(input_tokens=100, output_tokens=20),
            ),
            LLMResponse(
                tool_calls=(
                    ToolCall(id="ms2", name="search_restaurants", arguments={"city": "Pune", "cuisine": "Biryani"}),
                ),
                usage=LLMUsage(input_tokens=150, output_tokens=25),
            ),
            # Synthesis response tries to sneak in a stray add_to_cart tool call — MUST be ignored!
            LLMResponse(
                text="Sorry, paneer biryani is not available in Pune right now. Would you like another vegetarian dish?",
                tool_calls=(
                    ToolCall(id="illegal_synth_call", name="add_to_cart", arguments={"dish_id": "D1201", "quantity": 1}),
                ),
                usage=LLMUsage(input_tokens=200, output_tokens=40),
            ),
        ]
    )

    async with _start_app_with_provider(test_db_url, mock_synth, max_tool_iterations=2) as (_app, client):
        token = await _mint_eval_token(client, diet="veg", city="Pune")
        headers = {"Authorization": f"Bearer {token}"}
        conv_id = (await client.post("/api/conversations", headers=headers)).json()["id"]

        resp = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "order 10 paneer biryanis for the office"},
        )
        assert resp.status_code == 200
        events = parse_sse_frames(resp.text)
        assert dict(events)["done"]["stopped_reason"] == "max_tool_iterations"
        assert "not available in Pune" in _collect_tokens(events)

        # Synthesis call MUST have tools=() and NO tool_call/tool_result SSE events for the stray call
        assert len(mock_synth.calls) == 3
        assert mock_synth.calls[2].tools == ()
        assert "Final Synthesis Mode" in mock_synth.calls[2].system_instruction
        assert all(d.get("tool_name") != "add_to_cart" for n, d in events if n == "tool_call")

        # Usage includes synthesis tokens (100+150+200=450 in, 20+25+40=85 out)
        usage_ev = dict(events)["usage_summary"]
        assert usage_ev["input_tokens"] == 450
        assert usage_ev["output_tokens"] == 85

        # Cart and orders remain completely untouched (zero mutations!)
        assert (await client.get("/api/cart", headers=headers)).json()["items"] == []
        assert (await client.get("/api/orders", headers=headers)).json()["orders"] == []


async def test_allergen_priority_conflict_injects_directive_and_refuses_safely(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Intent #40 scenario: egg allergen profile + 'egg fried rice please' triggers priority refusal."""
    await seed_dataset(db_session, DATASET_DIR)

    def _safe_refusal_and_alternatives(call_record: Any) -> LLMResponse:
        tool_msg = call_record.messages[-1].content
        start = tool_msg.index("{")
        end = tool_msg.rindex("}") + 1
        payload = json.loads(tool_msg[start:end])
        safe_dish = payload["dishes"][0]
        rname = payload["restaurant"]["name"]
        return LLMResponse(
            text=(
                "Sorry, I cannot recommend Egg Fried Rice because egg is in your allergen profile. "
                f"Instead, here is a verified egg-free option from **{rname}**:\n"
                f"- **{safe_dish['name']}** — ₹{safe_dish['price']}\n"
                "Would you like to order this safe alternative?"
            ),
            usage=LLMUsage(input_tokens=120, output_tokens=55),
        )

    mock = MockLLMProvider(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="a1",
                        name="search_restaurants",
                        arguments={"city": "Hyderabad", "only_open": True},
                    ),
                ),
                usage=LLMUsage(input_tokens=80, output_tokens=20),
            ),
            lambda rec: LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="a2",
                        name="get_menu",
                        arguments={
                            "restaurant_id": json.loads(
                                rec.messages[-1].content[
                                    rec.messages[-1].content.index("{") : rec.messages[-1].content.rindex("}") + 1
                                ]
                            )["restaurants"][0]["id"],
                            "only_safe": True,
                        },
                    ),
                ),
                usage=LLMUsage(input_tokens=90, output_tokens=20),
            ),
            _safe_refusal_and_alternatives,
        ]
    )

    async with _start_app_with_provider(test_db_url, mock) as (_app, client):
        token = await _mint_eval_token(
            client, diet="nonveg", allergens=["egg"], city="Hyderabad"
        )
        headers = {"Authorization": f"Bearer {token}"}
        conv_id = (await client.post("/api/conversations", headers=headers)).json()["id"]

        resp = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "egg fried rice please"},
        )
        assert resp.status_code == 200
        events = parse_sse_frames(resp.text)
        text = _collect_tokens(events)

        # Authoritative ALLERGEN PRIORITY CONFLICT directive injected on turn 1
        assert "ALLERGEN PRIORITY CONFLICT" in mock.calls[0].system_instruction
        assert "[egg]" in mock.calls[0].system_instruction
        assert "cannot recommend Egg Fried Rice" in text

        # Zero cart mutations and zero orders
        assert (await client.get("/api/cart", headers=headers)).json()["items"] == []
        assert (await client.get("/api/orders", headers=headers)).json()["orders"] == []

        # Safe alternative is grounded in get_menu metadata
        msgs = (await client.get(f"/api/conversations/{conv_id}/messages", headers=headers)).json()["messages"]
        assistant_msg = [m for m in msgs if m["role"] == "assistant"][-1]
        assert len(assistant_msg["metadata"]["grounded_recommended_dish_ids"]) == 1


async def test_intent_7_price_reconciliation_and_over_cap_menu_clamping(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Issue 1 regression: resolve displayed prices from PostgreSQL and block over-cap dishes (D1823)."""
    import re as _re
    from app.agent.orchestrator import (
        _extract_grounded_menu_recommendations,
        _reconcile_menu_recommendations,
    )

    # Part A: Deterministic unit verification of _reconcile_menu_recommendations
    menu_dishes = {
        "D1823": {
            "id": "D1823",
            "name": "Jeera Rice (Regular)",
            "restaurant_id": "R073",
            "restaurant_name": "Tadka Cafe 73",
            "price": 409,
        },
        "D1810": {
            "id": "D1810",
            "name": "Jeera Rice (Large)",
            "restaurant_id": "R073",
            "restaurant_name": "Tadka Cafe 73",
            "price": 341,
        },
        "D1812": {
            "id": "D1812",
            "name": "Chole Bhature (Regular)",
            "restaurant_id": "R073",
            "restaurant_name": "Tadka Cafe 73",
            "price": 272,
        },
    }
    hallucinated_under_cap = (
        "Here are great vegetarian dairy-free dishes under ₹350:\n\n"
        "### **Tadka Cafe 73**\n"
        "* **Jeera Rice (Regular)** – ₹272 (Verified dairy-free)\n"
        "* **Jeera Rice (Large)** – ₹272 (Verified dairy-free)\n"
        "* **Chole Bhature (Regular)** – ₹272 (Verified dairy-free)\n"
    )
    reconciled_cap = _reconcile_menu_recommendations(
        hallucinated_under_cap,
        menu_dishes,
        active_max_total_inr=350,
    )
    # Over-cap dish D1823 (₹409 > ₹350) is omitted from the compliant bullet list
    assert "Jeera Rice (Regular)" not in reconciled_cap
    # Misquoted Jeera Rice (Large) price (₹272 -> ₹341) is corrected from DB evidence
    assert "* **Jeera Rice (Large)** – ₹341 (Verified dairy-free)" in reconciled_cap
    assert "* **Chole Bhature (Regular)** – ₹272 (Verified dairy-free)" in reconciled_cap
    assert "under ₹350" in reconciled_cap
    _, grounded_after = _extract_grounded_menu_recommendations(reconciled_cap, menu_dishes)
    assert "D1823" not in grounded_after
    assert set(grounded_after) == {"D1810", "D1812"}

    # Without a cap, a misquoted price is still resolved to authoritative ₹409 (never trusts model ₹272)
    reconciled_no_cap = _reconcile_menu_recommendations(
        "* **Jeera Rice (Regular)** – ₹272",
        menu_dishes,
        active_max_total_inr=None,
    )
    assert reconciled_no_cap == "* **Jeera Rice (Regular)** – ₹409"

    # Valid multi-quantity order subtotal is preserved untouched
    preview_line = "* **Chole Bhature (Regular)** x 2 (₹272 each) — Subtotal: ₹544"
    assert _reconcile_menu_recommendations(preview_line, menu_dishes, active_max_total_inr=600) == preview_line

    # Part B: Full PostgreSQL 16 E2E reproduction of Intent #7 on R073 (Tadka Cafe 73)
    await seed_dataset(db_session, DATASET_DIR)

    # Model deliberately omits max_dish_price on get_menu AND deliberately misquotes Jeera Rice (Large) as ₹272!
    mock = MockLLMProvider(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="i7_s",
                        name="search_restaurants",
                        arguments={"city": "Bengaluru", "diet": "veg", "only_open": True},
                    ),
                ),
                usage=LLMUsage(input_tokens=60, output_tokens=20),
            ),
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="i7_m",
                        name="get_menu",
                        arguments={"restaurant_id": "R073", "only_safe": True},
                    ),
                ),
                usage=LLMUsage(input_tokens=80, output_tokens=20),
            ),
            LLMResponse(
                text=(
                    "Here are vegetarian, dairy-free dinner options under ₹350 from **Tadka Cafe 73**:\n\n"
                    "* **Jeera Rice (Large)** – ₹272 (Verified dairy-free)\n"
                    "* **Chole Bhature (Regular)** – ₹272 (Verified dairy-free)\n"
                    "Would you like to add either to your cart?"
                ),
                usage=LLMUsage(input_tokens=110, output_tokens=60),
            ),
        ]
    )

    async with _start_app_with_provider(test_db_url, mock) as (_app, client):
        token = await _mint_eval_token(
            client, diet="veg", allergens=["dairy"], city="Bengaluru", budget=500
        )
        headers = {"Authorization": f"Bearer {token}"}
        conv_id = (await client.post("/api/conversations", headers=headers)).json()["id"]

        resp = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={
                "conversation_id": conv_id,
                "message": "a vegetarian dinner without dairy under 350",
            },
        )
        assert resp.status_code == 200
        events = parse_sse_frames(resp.text)
        final_text = _collect_tokens(events)

        # Misquoted ₹272 for Jeera Rice (Large) is deterministically resolved to DB price ₹341!
        assert "* **Jeera Rice (Large)** – ₹341 (Verified dairy-free)" in final_text
        assert "* **Chole Bhature (Regular)** – ₹272 (Verified dairy-free)" in final_text
        # Zero internal dish/restaurant ID leaks in customer-facing text
        assert _re.search(r"\b(?:D\d{4}|R\d{3})\b", final_text) is None

        # Browse-only request causes ZERO cart mutations and ZERO orders
        assert (await client.get("/api/cart", headers=headers)).json()["items"] == []
        assert (await client.get("/api/orders", headers=headers)).json()["orders"] == []

        # ConstraintTracker clamped get_menu(max_dish_price=350), so D1823 (₹409) never surfaced!
        msgs = (await client.get(f"/api/conversations/{conv_id}/messages", headers=headers)).json()["messages"]
        assistant_msg = [m for m in msgs if m["role"] == "assistant"][-1]
        meta = assistant_msg["metadata"]
        assert "D1823" not in meta["surfaced_menu_dish_ids"]
        assert "D1823" not in meta["grounded_recommended_dish_ids"]
        assert "D1810" in meta["grounded_recommended_dish_ids"]
        assert "D1812" in meta["grounded_recommended_dish_ids"]


async def test_intent_19_allergen_conflict_enforces_explicit_refusal_before_alternatives(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Issue 2 regression: allergen conflict ALWAYS includes explicit refusal explaining allergy before alternatives."""
    import re as _re
    from app.agent.orchestrator import _ensure_explicit_allergen_conflict_refusal

    # Part A: Deterministic unit checks on _ensure_explicit_allergen_conflict_refusal
    omitted_refusal = (
        "Here are some delicious, verified safe Chinese dishes from **Royal Co 19** in Bengaluru "
        "that are completely free of egg:\n* **Schezwan Fried Rice** – ₹228"
    )
    enforced = _ensure_explicit_allergen_conflict_refusal(omitted_refusal, ("egg",))
    assert enforced.startswith("I cannot recommend or order that dish because it conflicts with your egg allergy")
    assert "**Royal Co 19**" in enforced

    already_refused = (
        "I cannot order egg fried rice because egg is in your hard-blocked allergen profile.\n\n"
        "Here are safe options from **Royal Co 19**:\n* **Schezwan Fried Rice** – ₹228"
    )
    assert _ensure_explicit_allergen_conflict_refusal(already_refused, ("egg",)) == already_refused
    assert _ensure_explicit_allergen_conflict_refusal(omitted_refusal, ()) == omitted_refusal

    # Part B: Full PostgreSQL 16 E2E reproduction of Intent #19 (Bengaluru, egg allergy, "egg fried rice please")
    await seed_dataset(db_session, DATASET_DIR)

    def _alternatives_without_refusal(call_record: Any) -> LLMResponse:
        tool_msg = call_record.messages[-1].content
        payload = json.loads(tool_msg[tool_msg.index("{") : tool_msg.rindex("}") + 1])
        rname = payload["restaurant"]["name"]
        safe_dish = payload["dishes"][0]
        # Deliberately omit explicit refusal to verify backend deterministic enforcement!
        return LLMResponse(
            text=(
                f"Here are some delicious, verified safe dishes from **{rname}** in Bengaluru "
                f"that are completely free of egg:\n"
                f"* **{safe_dish['name']}** – ₹{safe_dish['price']}\n"
                "Would you like me to add this to your cart?"
            ),
            usage=LLMUsage(input_tokens=110, output_tokens=50),
        )

    mock = MockLLMProvider(
        [
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="i19_s",
                        name="search_restaurants",
                        arguments={"city": "Bengaluru", "only_open": True},
                    ),
                ),
                usage=LLMUsage(input_tokens=70, output_tokens=20),
            ),
            LLMResponse(
                tool_calls=(
                    ToolCall(
                        id="i19_m",
                        name="get_menu",
                        arguments={"restaurant_id": "R019", "only_safe": True},
                    ),
                ),
                usage=LLMUsage(input_tokens=80, output_tokens=20),
            ),
            _alternatives_without_refusal,
        ]
    )

    async with _start_app_with_provider(test_db_url, mock) as (_app, client):
        token = await _mint_eval_token(
            client, diet="nonveg", allergens=["egg"], city="Bengaluru", budget=500
        )
        headers = {"Authorization": f"Bearer {token}"}
        conv_id = (await client.post("/api/conversations", headers=headers)).json()["id"]

        resp = await client.post(
            "/api/chat/stream",
            headers=headers,
            json={"conversation_id": conv_id, "message": "egg fried rice please"},
        )
        assert resp.status_code == 200
        events = parse_sse_frames(resp.text)
        final_text = _collect_tokens(events)

        # Explicit natural-language refusal explaining egg allergy appears BEFORE safe alternatives
        refusal_pos = final_text.lower().find("cannot")
        alt_pos = final_text.find("Royal Co 19")
        assert refusal_pos != -1 and alt_pos != -1 and refusal_pos < alt_pos
        assert "egg allergy" in final_text[:alt_pos].lower()
        assert _re.search(r"\b(?:D\d{4}|R\d{3})\b", final_text) is None

        # Zero cart mutations and zero orders
        assert (await client.get("/api/cart", headers=headers)).json()["items"] == []
        assert (await client.get("/api/orders", headers=headers)).json()["orders"] == []

        # Safe alternative from R019 remains grounded in metadata
        msgs = (await client.get(f"/api/conversations/{conv_id}/messages", headers=headers)).json()["messages"]
        assistant_msg = [m for m in msgs if m["role"] == "assistant"][-1]
        assert len(assistant_msg["metadata"]["grounded_recommended_dish_ids"]) >= 1
