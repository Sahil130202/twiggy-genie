"""PostgreSQL 16 concurrency regression tests for F-18 (SSE DB pool self-deadlock).

Verifies that POST /api/chat/stream releases its authentication and conversation
ownership DB session BEFORE StreamingResponse begins:
- With db_pool_size=2 and db_max_overflow=0, 12 concurrent SSE chat streams
  (executing real MCP tool calls and awaiting slow LLM I/O) complete cleanly
  with zero QueuePool timeouts.
- Zero `idle in transaction` sessions linger in PostgreSQL `pg_stat_activity`
  after initial request validation.
- Authentication (401) and conversation ownership (404) checks still execute
  before streaming and release connections immediately.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.agent.providers.base import (
    LLMMessage,
    LLMProvider,
    LLMResponse,
    LLMUsage,
    ToolCall,
    ToolDeclaration,
)
from app.core.config import Settings
from app.main import create_app
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR, TEST_JWT_SECRET


class _DelayedToolCallingProvider(LLMProvider):
    """Deterministic async provider that synchronizes concurrent streams and probes DB pool state."""

    def __init__(
        self,
        *,
        expected_concurrent_streams: int,
        observer_engine: AsyncEngine,
        app_engine_getter: Any,
    ) -> None:
        self._expected_concurrent_streams = expected_concurrent_streams
        self._observer_engine = observer_engine
        self._app_engine_getter = app_engine_getter
        self._first_turn_arrivals = 0
        self._all_arrived = asyncio.Event()
        self.barrier_checkedout_count: int | None = None
        self.barrier_idle_in_tx_count: int | None = None
        self.peak_concurrent_llm_waits = 0
        self._active_llm_waits = 0

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def model_name(self) -> str:
        return "mock-sse-pool-concurrency"

    def convert_tools(self, tools: list[ToolDeclaration] | tuple[ToolDeclaration, ...]) -> list[dict[str, Any]]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "parameters": t.input_schema,
            }
            for t in tools
        ]

    async def generate(
        self,
        *,
        system_instruction: str,
        messages: list[LLMMessage] | tuple[LLMMessage, ...],
        tools: list[ToolDeclaration] | tuple[ToolDeclaration, ...],
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        _ = (system_instruction, tools, timeout_seconds)
        has_tool_result = any(m.role == "tool" for m in messages)
        self._active_llm_waits += 1
        if self._active_llm_waits > self.peak_concurrent_llm_waits:
            self.peak_concurrent_llm_waits = self._active_llm_waits
        try:
            if not has_tool_result and self._expected_concurrent_streams > 1:
                # Synchronize all N streams inside StreamingResponse simultaneously
                # right after POST /api/chat/stream completed initial auth/conversation validation.
                self._first_turn_arrivals += 1
                if self._first_turn_arrivals == self._expected_concurrent_streams:
                    app_engine = self._app_engine_getter()
                    self.barrier_checkedout_count = int(app_engine.pool.checkedout())
                    async with self._observer_engine.connect() as conn:
                        idle_in_tx = (
                            await conn.execute(
                                text(
                                    "SELECT count(*) FROM pg_stat_activity "
                                    "WHERE datname = current_database() "
                                    "AND pid <> pg_backend_pid() "
                                    "AND state = 'idle in transaction'"
                                )
                            )
                        ).scalar_one()
                        self.barrier_idle_in_tx_count = int(idle_in_tx)
                    self._all_arrived.set()
                else:
                    await asyncio.wait_for(self._all_arrived.wait(), timeout=15.0)
            else:
                await asyncio.sleep(0.02)
        finally:
            self._active_llm_waits -= 1

        if not has_tool_result:
            return LLMResponse(
                tool_calls=(
                    ToolCall(
                        id=f"tc-{uuid.uuid4().hex[:8]}",
                        name="search_restaurants",
                        arguments={"city": "Bengaluru", "only_open": True},
                    ),
                ),
                finish_reason="tool_calls",
                usage=LLMUsage(input_tokens=40, output_tokens=15),
                provider=self.provider_name,
                model=self.model_name,
            )

        return LLMResponse(
            text="Here are verified vegetarian restaurants open in Bengaluru right now.",
            finish_reason="stop",
            usage=LLMUsage(input_tokens=80, output_tokens=20),
            provider=self.provider_name,
            model=self.model_name,
        )


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        block = block.strip()
        if not block:
            continue
        ev_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


@asynccontextmanager
async def _constrained_pool_app(
    test_db_url: str,
    provider: LLMProvider,
) -> AsyncIterator[tuple[Any, AsyncClient]]:
    """Run real app with tiny DB pool (size=2, max_overflow=0) to expose any pool leak."""
    app = create_app(
        Settings(
            database_url=test_db_url,
            jwt_secret=TEST_JWT_SECRET,
            environment="test",
            log_level="WARNING",
            db_pool_size=2,
            db_max_overflow=0,
            enable_eval_token_endpoint=True,
            eval_token_ttl_minutes=120,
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
            timeout=60.0,
        ) as client:
            yield app, client
    finally:
        stop.set()
        await task


async def test_sse_twelve_concurrent_streams_with_pool_size_2_zero_deadlock_and_zero_idle_in_tx(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """F-18 regression: 12 concurrent SSE chat streams succeed with db_pool_size=2, max_overflow=0."""
    await seed_dataset(db_session, DATASET_DIR)
    # Close fixture session's implicit transaction before observing pg_stat_activity.
    await db_session.rollback()

    observer_engine = create_async_engine(test_db_url, poolclass=NullPool)
    app_ref: dict[str, Any] = {}
    provider = _DelayedToolCallingProvider(
        expected_concurrent_streams=12,
        observer_engine=observer_engine,
        app_engine_getter=lambda: app_ref["app"].state.engine,
    )

    try:
        async with _constrained_pool_app(test_db_url, provider) as (app, client):
            app_ref["app"] = app

            # Verify pool settings are genuinely constrained to 2 total connections.
            assert app.state.engine.pool.size() == 2
            assert app.state.engine.pool._max_overflow == 0

            # Provision 12 distinct authenticated users.
            # Half pre-create a conversation (exercises the read-only conversation ownership
            # branch that previously left PostgreSQL `idle in transaction` during streaming),
            # half omit conversation_id (exercises inline conversation creation).
            stream_specs: list[tuple[str, str | None]] = []
            for idx in range(12):
                tok_resp = await client.post(
                    "/api/eval/token",
                    json={"diet": "veg", "city": "Bengaluru", "budget": 500},
                )
                assert tok_resp.status_code == 200
                token = tok_resp.json()["token"]
                conv_id: str | None = None
                if idx < 6:
                    c_resp = await client.post(
                        "/api/conversations",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    assert c_resp.status_code == 201
                    conv_id = c_resp.json()["id"]
                stream_specs.append((token, conv_id))

            async def _run_one_stream(token: str, conv_id: str | None, idx: int) -> tuple[int, list[tuple[str, dict[str, Any]]]]:
                body: dict[str, Any] = {"message": f"Find open veg restaurants in Bengaluru ({idx})"}
                if conv_id is not None:
                    body["conversation_id"] = conv_id
                resp = await client.post(
                    "/api/chat/stream",
                    headers={"Authorization": f"Bearer {token}"},
                    json=body,
                )
                assert resp.status_code == 200, f"Stream {idx} failed: {resp.status_code} {resp.text}"
                assert resp.headers.get("x-conversation-id")
                if conv_id is not None:
                    assert resp.headers["x-conversation-id"] == conv_id
                return resp.status_code, _parse_sse_events(resp.text)

            # Fire all 12 SSE streams concurrently against the 2-connection pool.
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        _run_one_stream(tok, cid, i)
                        for i, (tok, cid) in enumerate(stream_specs)
                    )
                ),
                timeout=30.0,
            )

            assert len(results) == 12
            for idx, (status_code, events) in enumerate(results):
                assert status_code == 200
                event_names = [name for name, _ in events]
                assert "tool_call" in event_names, f"Stream {idx} missing tool_call"
                assert "tool_result" in event_names, f"Stream {idx} missing tool_result"
                assert "token" in event_names, f"Stream {idx} missing token"
                assert "error" not in event_names, f"Stream {idx} emitted error: {events}"
                assert event_names[-1] == "done"
                assert events[-1][1]["status"] == "completed"

            # Confirm all 12 streams overlapped inside StreamingResponse simultaneously
            # (6x the pool capacity of 2!) with ZERO checked-out connections and ZERO
            # PostgreSQL idle-in-transaction sessions.
            assert provider.peak_concurrent_llm_waits == 12
            assert provider.barrier_checkedout_count == 0, (
                f"Expected 0 checked-out pool connections while 12 SSE streams awaited LLM, "
                f"observed {provider.barrier_checkedout_count}"
            )
            assert provider.barrier_idle_in_tx_count == 0, (
                f"Expected 0 PostgreSQL idle-in-transaction sessions while 12 SSE streams "
                f"awaited LLM, observed {provider.barrier_idle_in_tx_count}"
            )

            # After all streams finish, zero connections remain checked out or idle in tx.
            assert app.state.engine.pool.checkedout() == 0
            async with observer_engine.connect() as conn:
                post_idle_in_tx = (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "AND pid <> pg_backend_pid() "
                            "AND state = 'idle in transaction'"
                        )
                    )
                ).scalar_one()
                assert post_idle_in_tx == 0
    finally:
        await observer_engine.dispose()


async def test_sse_prestream_auth_and_conversation_isolation_release_pool_cleanly(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Verify F-18 refactor preserves 401/404 isolation and leaves zero leaked connections."""
    await db_session.rollback()
    observer_engine = create_async_engine(test_db_url, poolclass=NullPool)
    app_ref: dict[str, Any] = {}
    provider = _DelayedToolCallingProvider(
        expected_concurrent_streams=1,
        observer_engine=observer_engine,
        app_engine_getter=lambda: app_ref["app"].state.engine,
    )

    try:
        async with _constrained_pool_app(test_db_url, provider) as (app, client):
            app_ref["app"] = app

            # 1. Missing / malformed token -> 401 JSON before streaming.
            r_unauth = await client.post("/api/chat/stream", json={"message": "Hello"})
            assert r_unauth.status_code == 401
            assert r_unauth.json()["error"]["code"] == "UNAUTHORIZED"

            # 2. Cross-user conversation_id -> 404 JSON before streaming.
            t_a = (
                await client.post(
                    "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
                )
            ).json()["token"]
            t_b = (
                await client.post(
                    "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
                )
            ).json()["token"]
            conv_b = (
                await client.post(
                    "/api/conversations",
                    headers={"Authorization": f"Bearer {t_b}"},
                )
            ).json()["id"]

            r_cross = await client.post(
                "/api/chat/stream",
                headers={"Authorization": f"Bearer {t_a}"},
                json={"conversation_id": conv_b, "message": "Hijack B's chat"},
            )
            assert r_cross.status_code == 404
            assert r_cross.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

            # 3. Nonexistent conversation_id -> 404 JSON before streaming.
            r_missing = await client.post(
                "/api/chat/stream",
                headers={"Authorization": f"Bearer {t_a}"},
                json={"conversation_id": str(uuid.uuid4()), "message": "Unknown chat"},
            )
            assert r_missing.status_code == 404
            assert r_missing.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

            assert app.state.engine.pool.checkedout() == 0
            async with observer_engine.connect() as conn:
                idle_in_tx = (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "AND pid <> pg_backend_pid() "
                            "AND state = 'idle in transaction'"
                        )
                    )
                ).scalar_one()
                assert idle_in_tx == 0
    finally:
        await observer_engine.dispose()
