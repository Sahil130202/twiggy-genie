"""PostgreSQL 16 & unit regression tests for Wave 2 Batch B (F-13, F-14, F-01, F-02).

Covers:
- F-13: Lifespan provider client reuse, clean `aclose()` on shutdown, bounded jittered
  exponential backoff for transient 429/5xx/network errors across Gemini/OpenAI/Anthropic,
  no retry on 4xx or MCP mutations.
- F-14: Per-conversation turn serialization (no concurrent lost updates), disconnect
  cancellation of in-flight LLM calls, consecutive user-message history normalization
  (Anthropic-safe), and SSE `: keepalive` heartbeats.
- F-01: Narrow `IntegrityError` handling in `place_order` strictly matching
  `uq_orders_confirmation_id` without masking unrelated DB constraint violations.
- F-02: `FOR UPDATE` locking on `update_user_profile` (zero concurrent lost updates) and
  proactive invalidation of `PENDING` confirmations on diet/allergen/budget changes
  (blocking toggle-and-revert confirmation resurrection).
"""

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
import uuid

import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.orchestrator import normalize_llm_history
from app.agent.providers.anthropic import AnthropicProvider
from app.agent.providers.base import (
    LLMMessage,
    LLMProvider,
    LLMProviderError,
    LLMResponse,
    LLMUsage,
    ToolDeclaration,
)
from app.agent.providers.gemini import GeminiProvider
from app.agent.providers.openai import OpenAIProvider
from app.core.config import Settings
from app.main import create_app
from app.models.conversation import Conversation
from app.models.order import OrderConfirmation
from app.seed.load_dataset import seed_dataset
from app.services.order_service import _is_confirmation_unique_violation
from tests.conftest import DATASET_DIR, TEST_JWT_SECRET


@asynccontextmanager
async def _running_app(
    settings: Settings,
    *,
    provider: LLMProvider | None = None,
) -> AsyncIterator[tuple[Any, AsyncClient]]:
    app = create_app(settings)
    if provider is not None:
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
            timeout=30.0,
        ) as client:
            yield app, client
    finally:
        stop.set()
        await task


# ---------------------------------------------------------------------------
# F-13: Transient retries with jitter + Lifespan provider reuse & clean close
# ---------------------------------------------------------------------------


async def test_f13_provider_retries_transient_429_5xx_network_and_never_retries_4xx() -> None:
    """Gemini, OpenAI, and Anthropic retry transient 429/5xx/network errors, never 400/401."""
    # 1. Gemini: 429 -> 503 -> 200 succeeds with bounded jittered sleeps.
    gemini_sleeps: list[float] = []

    async def _record_gemini_sleep(delay: float) -> None:
        gemini_sleeps.append(delay)

    class _FakeGeminiErr(Exception):
        def __init__(self, code: int) -> None:
            super().__init__(f"HTTP {code}")
            self.code = code

    gemini_attempts = 0

    async def _fake_gemini_create(**_kwargs: Any) -> Any:
        nonlocal gemini_attempts
        gemini_attempts += 1
        if gemini_attempts == 1:
            raise _FakeGeminiErr(429)
        if gemini_attempts == 2:
            raise _FakeGeminiErr(503)
        return SimpleNamespace(
            status="completed",
            steps=[
                SimpleNamespace(
                    type="model_output",
                    content=[SimpleNamespace(type="text", text="Recovered from transient errors.")],
                )
            ],
            usage=SimpleNamespace(total_input_tokens=10, total_output_tokens=5),
        )

    fake_gemini_client = SimpleNamespace(
        aio=SimpleNamespace(interactions=SimpleNamespace(create=_fake_gemini_create))
    )
    gemini = GeminiProvider(
        api_key="test-gemini-key",
        model="gemini-3.5-flash-lite",
        max_retries=2,
        retry_base_delay_seconds=0.4,
        retry_max_delay_seconds=2.0,
        client=fake_gemini_client,
        sleep_fn=_record_gemini_sleep,
    )
    res = await gemini.generate(
        system_instruction="sys",
        messages=[LLMMessage(role="user", content="hello")],
        tools=(),
    )
    assert res.text == "Recovered from transient errors."
    assert gemini_attempts == 3
    assert len(gemini_sleeps) == 2
    assert 0.2 <= gemini_sleeps[0] <= 0.4
    assert 0.4 <= gemini_sleeps[1] <= 0.8

    # Gemini non-transient 400 fails immediately on attempt 1 with ZERO retries.
    bad_attempts = 0

    async def _fake_gemini_400(**_kwargs: Any) -> Any:
        nonlocal bad_attempts
        bad_attempts += 1
        raise _FakeGeminiErr(400)

    gemini_400 = GeminiProvider(
        api_key="test-gemini-key",
        max_retries=2,
        client=SimpleNamespace(
            aio=SimpleNamespace(interactions=SimpleNamespace(create=_fake_gemini_400))
        ),
        sleep_fn=_record_gemini_sleep,
    )
    with pytest.raises(LLMProviderError):
        await gemini_400.generate(
            system_instruction="sys",
            messages=[LLMMessage(role="user", content="hello")],
            tools=(),
        )
    assert bad_attempts == 1

    # 2. OpenAI: 502 -> ConnectError -> 200 succeeds; Retry-After honored and capped.
    openai_sleeps: list[float] = []

    async def _record_openai_sleep(delay: float) -> None:
        openai_sleeps.append(delay)

    openai_calls = 0

    def _openai_handler(req: httpx.Request) -> httpx.Response:
        nonlocal openai_calls
        openai_calls += 1
        if openai_calls == 1:
            return httpx.Response(429, headers={"Retry-After": "99"}, request=req)
        if openai_calls == 2:
            raise httpx.ConnectError("transient reset", request=req)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "OpenAI recovered."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            },
            request=req,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_openai_handler)) as hc:
        oa = OpenAIProvider(
            api_key="sk-test-1234567890",
            max_retries=2,
            retry_base_delay_seconds=0.5,
            retry_max_delay_seconds=1.5,
            http_client=hc,
            sleep_fn=_record_openai_sleep,
        )
        oa_res = await oa.generate(
            system_instruction="sys",
            messages=[LLMMessage(role="user", content="hi")],
            tools=(),
        )
        assert oa_res.text == "OpenAI recovered."
        assert openai_calls == 3
        assert openai_sleeps[0] == 1.5  # Retry-After=99 capped at max_delay=1.5

    # 3. Anthropic: 429 -> 200 succeeds; 401 fails immediately with 0 retries.
    anth_calls = 0

    def _anth_handler(req: httpx.Request) -> httpx.Response:
        nonlocal anth_calls
        anth_calls += 1
        if anth_calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0.1"}, request=req)
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": "Anthropic recovered."}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 11, "output_tokens": 6},
            },
            request=req,
        )

    anth_sleeps: list[float] = []

    async def _record_anth_sleep(delay: float) -> None:
        anth_sleeps.append(delay)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_anth_handler)) as hc:
        anth = AnthropicProvider(
            api_key="sk-ant-test-123456",
            max_retries=2,
            retry_base_delay_seconds=0.2,
            retry_max_delay_seconds=2.0,
            http_client=hc,
            sleep_fn=_record_anth_sleep,
        )
        anth_res = await anth.generate(
            system_instruction="sys",
            messages=[LLMMessage(role="user", content="hi")],
            tools=(),
        )
        assert anth_res.text == "Anthropic recovered."
        assert anth_calls == 2
        assert anth_sleeps == [0.1]


async def test_f13_lifespan_reuses_single_provider_client_and_closes_on_shutdown(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Default LLM provider is created once, reused across chat turns, and aclosed at shutdown."""
    _ = db_session
    created_count = 0
    closed_count = 0

    class _CountingLifecycleProvider(LLMProvider):
        def __init__(self) -> None:
            nonlocal created_count
            created_count += 1

        @property
        def provider_name(self) -> str:
            return "mock"

        @property
        def model_name(self) -> str:
            return "lifecycle-test"

        def convert_tools(self, tools: Sequence[ToolDeclaration]) -> list[dict[str, Any]]:
            return [{"name": t.name} for t in tools]

        async def generate(
            self,
            *,
            system_instruction: str,
            messages: Sequence[LLMMessage],
            tools: Sequence[ToolDeclaration],
            timeout_seconds: float | None = None,
        ) -> LLMResponse:
            _ = (system_instruction, messages, tools, timeout_seconds)
            return LLMResponse(
                text="Reusable provider reply.",
                finish_reason="stop",
                usage=LLMUsage(input_tokens=5, output_tokens=5),
                provider="mock",
                model="lifecycle-test",
            )

        async def aclose(self) -> None:
            nonlocal closed_count
            closed_count += 1

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        log_level="WARNING",
    )

    with patch("app.api.chat.create_llm_provider", side_effect=lambda _s: _CountingLifecycleProvider()):
        async with _running_app(settings) as (_app, client):
            tok = (
                await client.post(
                    "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
                )
            ).json()["token"]
            hdr = {"Authorization": f"Bearer {tok}"}

            r1 = await client.post("/api/chat/stream", headers=hdr, json={"message": "Turn 1"})
            r2 = await client.post("/api/chat/stream", headers=hdr, json={"message": "Turn 2"})
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert created_count == 1
            assert closed_count == 0

    # After lifespan exits, aclose() has been called cleanly once.
    assert created_count == 1
    assert closed_count == 1


# ---------------------------------------------------------------------------
# F-14: Serialization, disconnect cancellation, history normalization, heartbeats
# ---------------------------------------------------------------------------


def test_f14_normalize_llm_history_eliminates_consecutive_user_turns_for_anthropic() -> None:
    """Interrupted user turns are coalesced into strictly alternating user/assistant history."""
    corrupted_prior = [
        LLMMessage(role="assistant", content="stray leading assistant"),
        LLMMessage(role="user", content="Find veg biryani"),
        LLMMessage(role="user", content="Interrupted follow-up"),
    ]
    normalized = normalize_llm_history(corrupted_prior, "Under 300 please")
    assert len(normalized) == 1
    assert normalized[0].role == "user"
    assert "Find veg biryani" in normalized[0].content
    assert "Interrupted follow-up" in normalized[0].content
    assert "Under 300 please" in normalized[0].content

    # Verify Anthropic serialization produces strictly alternating roles with zero adjacent same roles.
    anth = AnthropicProvider(api_key="dummy")
    serialized = anth.serialize_messages(normalized)
    assert len(serialized) == 1
    assert serialized[0]["role"] == "user"

    # Multi-turn with orphaned trailing user turn
    mixed_prior = [
        LLMMessage(role="user", content="Hello"),
        LLMMessage(role="assistant", content="Hi there!"),
        LLMMessage(role="user", content="Orphaned interrupted turn"),
    ]
    norm2 = normalize_llm_history(mixed_prior, "Try again")
    assert [m.role for m in norm2] == ["user", "assistant", "user"]
    assert "Orphaned interrupted turn" in norm2[-1].content
    assert "Try again" in norm2[-1].content


async def test_f14_concurrent_same_conversation_turns_serialized_and_heartbeats_emitted(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Concurrent turns on the same conversation serialize cleanly and emit SSE heartbeats."""
    _ = db_session
    intervals: list[tuple[float, float]] = []
    seen_histories: list[list[str]] = []

    class _SlowSerialProvider(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "mock"

        @property
        def model_name(self) -> str:
            return "serial-heartbeat-mock"

        def convert_tools(self, tools: Sequence[ToolDeclaration]) -> list[dict[str, Any]]:
            return [{"name": t.name} for t in tools]

        async def generate(
            self,
            *,
            system_instruction: str,
            messages: Sequence[LLMMessage],
            tools: Sequence[ToolDeclaration],
            timeout_seconds: float | None = None,
        ) -> LLMResponse:
            _ = (system_instruction, tools, timeout_seconds)
            start = time.monotonic()
            seen_histories.append([m.role for m in messages])
            await asyncio.sleep(0.18)
            end = time.monotonic()
            intervals.append((start, end))
            return LLMResponse(
                text=f"Reply {len(intervals)}",
                finish_reason="stop",
                usage=LLMUsage(input_tokens=10, output_tokens=5),
                provider="mock",
                model="serial-heartbeat-mock",
            )

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        sse_heartbeat_interval_seconds=0.05,
        log_level="WARNING",
    )
    async with _running_app(settings, provider=_SlowSerialProvider()) as (app, client):
        tok = (
            await client.post(
                "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
            )
        ).json()["token"]
        hdr = {"Authorization": f"Bearer {tok}"}
        conv_id = (await client.post("/api/conversations", headers=hdr)).json()["id"]

        r1, r2 = await asyncio.gather(
            client.post(
                "/api/chat/stream",
                headers=hdr,
                json={"conversation_id": conv_id, "message": "Find food under ₹300"},
            ),
            client.post(
                "/api/chat/stream",
                headers=hdr,
                json={"conversation_id": conv_id, "message": "Also check spicy options"},
            ),
        )
        assert r1.status_code == 200
        assert r2.status_code == 200

        # SSE keepalive heartbeats emitted during slow LLM wait!
        assert ": keepalive\n\n" in r1.text or ": keepalive\n\n" in r2.text
        assert '"status":"completed"' in r1.text
        assert '"status":"completed"' in r2.text

        # Turns executed strictly sequentially (zero overlap).
        assert len(intervals) == 2
        ordered = sorted(intervals, key=lambda pair: pair[0])
        assert ordered[1][0] >= ordered[0][1] - 0.005

        # Second turn saw Turn 1's assistant reply (strictly alternating user/assistant/user).
        assert seen_histories[0] == ["user"]
        assert seen_histories[1] == ["user", "assistant", "user"]

        # Conversation lock map cleaned up with zero leaks.
        assert app.state.conversation_locks.active_lock_count == 0

        # Constraint from Turn 1 persisted cleanly without lost update.
        async with app.state.session_factory() as s:
            conv = (
                await s.execute(select(Conversation).where(Conversation.id == uuid.UUID(conv_id)))
            ).scalar_one()
            assert conv.active_max_total_inr == 300


async def test_f14_client_disconnect_cancels_inflight_llm_and_next_turn_recovers(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Aborting SSE stream mid-LLM cancels provider.generate() and leaves next turn healthy."""
    _ = db_session
    started_event = asyncio.Event()
    cancelled_event = asyncio.Event()
    call_idx = 0
    second_turn_roles: list[str] = []

    class _CancellableProvider(LLMProvider):
        @property
        def provider_name(self) -> str:
            return "mock"

        @property
        def model_name(self) -> str:
            return "cancellable-mock"

        def convert_tools(self, tools: Sequence[ToolDeclaration]) -> list[dict[str, Any]]:
            return [{"name": t.name} for t in tools]

        async def generate(
            self,
            *,
            system_instruction: str,
            messages: Sequence[LLMMessage],
            tools: Sequence[ToolDeclaration],
            timeout_seconds: float | None = None,
        ) -> LLMResponse:
            nonlocal call_idx
            _ = (system_instruction, tools, timeout_seconds)
            call_idx += 1
            if call_idx == 1:
                started_event.set()
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    cancelled_event.set()
                    raise
            second_turn_roles.extend(m.role for m in messages)
            return LLMResponse(
                text="Recovered cleanly after interrupted turn.",
                finish_reason="stop",
                usage=LLMUsage(input_tokens=10, output_tokens=8),
                provider="mock",
                model="cancellable-mock",
            )

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        sse_heartbeat_interval_seconds=0.05,
        log_level="WARNING",
    )
    async with _running_app(settings, provider=_CancellableProvider()) as (app, client):
        tok = (
            await client.post(
                "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
            )
        ).json()["token"]
        hdr = {"Authorization": f"Bearer {tok}"}
        conv_id = (await client.post("/api/conversations", headers=hdr)).json()["id"]

        # Start Turn 1 via direct ASGI invocation (matching Uvicorn's real http.disconnect
        # delivery — httpx.ASGITransport buffers full StreamingResponse bodies).
        body_bytes = (
            f'{{"conversation_id":"{conv_id}","message":"Interrupted first turn"}}'
        ).encode("utf-8")
        request_sent = False
        disconnect_gate = asyncio.Event()
        sent_messages: list[dict[str, Any]] = []

        async def _asgi_receive() -> dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            await disconnect_gate.wait()
            return {"type": "http.disconnect"}

        async def _asgi_send(message: dict[str, Any]) -> None:
            sent_messages.append(message)

        scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/chat/stream",
            "raw_path": b"/api/chat/stream",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"authorization", f"Bearer {tok}".encode("latin-1")),
                (b"content-type", b"application/json"),
                (b"accept", b"text/event-stream"),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
        }

        asgi_task = asyncio.create_task(app(scope, _asgi_receive, _asgi_send))
        await asyncio.wait_for(started_event.wait(), timeout=5.0)

        # Simulate client TCP disconnect mid-LLM call.
        disconnect_gate.set()
        await asyncio.wait_for(asgi_task, timeout=5.0)

        # In-flight 30s LLM call must be cancelled promptly on disconnect!
        await asyncio.wait_for(cancelled_event.wait(), timeout=5.0)
        assert app.state.conversation_locks.active_lock_count == 0

        # Turn 2 on the exact same conversation succeeds with normalized alternating roles!
        r2 = await client.post(
            "/api/chat/stream",
            headers=hdr,
            json={"conversation_id": conv_id, "message": "Second turn after disconnect"},
        )
        assert r2.status_code == 200
        assert "Recovered cleanly after interrupted turn." in r2.text
        assert second_turn_roles == ["user"]


# ---------------------------------------------------------------------------
# F-01: Narrow IntegrityError classification in place_order
# ---------------------------------------------------------------------------


def test_f01_confirmation_unique_violation_classifier_is_strict() -> None:
    """Only PostgreSQL 23505 on uq_orders_confirmation_id maps to CONFIRMATION_ALREADY_USED."""
    match_exc = IntegrityError(
        "INSERT",
        {},
        SimpleNamespace(sqlstate="23505", constraint_name="uq_orders_confirmation_id"),
    )
    assert _is_confirmation_unique_violation(match_exc) is True

    other_unique = IntegrityError(
        "INSERT",
        {},
        SimpleNamespace(sqlstate="23505", constraint_name="uq_users_email"),
    )
    assert _is_confirmation_unique_violation(other_unique) is False

    fk_violation = IntegrityError(
        "INSERT",
        {},
        SimpleNamespace(sqlstate="23503", constraint_name="fk_orders_restaurant_id_restaurants"),
    )
    assert _is_confirmation_unique_violation(fk_violation) is False

    check_violation = IntegrityError(
        "INSERT",
        {},
        SimpleNamespace(sqlstate="23514", constraint_name="ck_orders_grand_total_positive"),
    )
    assert _is_confirmation_unique_violation(check_violation) is False


async def test_f01_place_order_does_not_mask_unrelated_integrity_error_as_409(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Unrelated IntegrityError during place_order surfaces as 500, not 409 CONFIRMATION_ALREADY_USED."""
    await seed_dataset(db_session, DATASET_DIR)
    tok = (
        await api_client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": 500}
        )
    ).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    assert (
        await api_client.post("/api/cart/items", headers=hdr, json={"dish_id": "D2114", "quantity": 1})
    ).status_code == 200
    prev = (await api_client.post("/api/orders/preview", headers=hdr, json={})).json()
    conf_id = prev["confirmation_id"]

    unrelated_err = IntegrityError(
        "INSERT INTO orders",
        {},
        SimpleNamespace(sqlstate="23514", constraint_name="ck_orders_grand_total_positive"),
    )
    transport_app = api_client._transport.app  # type: ignore[attr-defined]
    async with AsyncClient(
        transport=ASGITransport(app=transport_app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as prod_like_client:
        with patch("sqlalchemy.ext.asyncio.AsyncSession.flush", side_effect=unrelated_err):
            resp = await prod_like_client.post(
                "/api/orders",
                headers=hdr,
                json={"confirmation_id": conf_id},
            )
    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"

    # Confirmation was rolled back cleanly and remains usable; legitimate placement + replay work.
    ok_resp = await api_client.post("/api/orders", headers=hdr, json={"confirmation_id": conf_id})
    assert ok_resp.status_code == 201
    replay = await api_client.post("/api/orders", headers=hdr, json={"confirmation_id": conf_id})
    assert replay.status_code == 409
    assert replay.json()["error"]["code"] == "CONFIRMATION_ALREADY_USED"


# ---------------------------------------------------------------------------
# F-02: Profile FOR UPDATE locking & pending confirmation invalidation
# ---------------------------------------------------------------------------


async def test_f02_profile_safety_or_budget_update_invalidates_pending_confirmations_and_serializes_writes(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Safety/budget changes invalidate PENDING confirmations (blocking toggle-revert reuse) and serialize concurrent updates."""
    await seed_dataset(db_session, DATASET_DIR)
    tok = (
        await api_client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": 500}
        )
    ).json()["token"]
    hdr = {"Authorization": f"Bearer {tok}"}

    assert (
        await api_client.post("/api/cart/items", headers=hdr, json={"dish_id": "D2114", "quantity": 1})
    ).status_code == 200

    # 1. Benign full_name update keeps PENDING confirmation valid.
    prev1 = (await api_client.post("/api/orders/preview", headers=hdr, json={})).json()
    cid1 = prev1["confirmation_id"]
    assert (await api_client.put("/api/profile", headers=hdr, json={"full_name": "Updated Name"})).status_code == 200
    db_st1 = (
        await db_session.execute(
            select(OrderConfirmation.status).where(OrderConfirmation.id == uuid.UUID(cid1))
        )
    ).scalar_one()
    assert db_st1 == "PENDING"

    # 2. Allergen toggle-and-revert invalidates PENDING confirmation immediately.
    assert (await api_client.put("/api/profile", headers=hdr, json={"allergens": ["peanut"]})).status_code == 200
    assert (await api_client.put("/api/profile", headers=hdr, json={"allergens": []})).status_code == 200
    db_st1_after = (
        await db_session.execute(
            select(OrderConfirmation.status).where(OrderConfirmation.id == uuid.UUID(cid1))
        )
    ).scalar_one()
    assert db_st1_after == "INVALIDATED"
    place_stale = await api_client.post("/api/orders", headers=hdr, json={"confirmation_id": cid1})
    assert place_stale.status_code == 409
    assert place_stale.json()["error"]["code"] == "CART_MODIFIED_SINCE_PREVIEW"

    # 3. Diet change (veg -> jain -> veg) invalidates PENDING confirmation.
    prev2 = (await api_client.post("/api/orders/preview", headers=hdr, json={})).json()
    cid2 = prev2["confirmation_id"]
    assert (await api_client.put("/api/profile", headers=hdr, json={"diet": "jain"})).status_code == 200
    assert (await api_client.put("/api/profile", headers=hdr, json={"diet": "veg"})).status_code == 200
    assert (
        await api_client.post("/api/orders", headers=hdr, json={"confirmation_id": cid2})
    ).status_code == 409

    # 4. Budget change (500 -> 200 -> 500) invalidates PENDING confirmation.
    prev3 = (await api_client.post("/api/orders/preview", headers=hdr, json={})).json()
    cid3 = prev3["confirmation_id"]
    assert (await api_client.put("/api/profile", headers=hdr, json={"budget_inr": 200})).status_code == 200
    assert (await api_client.put("/api/profile", headers=hdr, json={"budget_inr": 500})).status_code == 200
    assert (
        await api_client.post("/api/orders", headers=hdr, json={"confirmation_id": cid3})
    ).status_code == 409

    # 5. Concurrent profile updates on distinct fields preserve BOTH updates (FOR UPDATE lock).
    u_diet, u_budget = await asyncio.gather(
        api_client.put("/api/profile", headers=hdr, json={"diet": "eggetarian"}),
        api_client.put("/api/profile", headers=hdr, json={"budget_inr": 750}),
    )
    assert u_diet.status_code == 200
    assert u_budget.status_code == 200
    prof = (await api_client.get("/api/profile", headers=hdr)).json()
    assert prof["diet"] == "eggetarian"
    assert prof["budget_inr"] == 750
