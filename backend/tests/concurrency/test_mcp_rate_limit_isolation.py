"""PostgreSQL 16 isolation tests for F-06 (per-user MCP rate limiting vs shared loopback IP).

Verifies:
1. Authenticated `/mcp` traffic is rate-limited by authenticated `user_id`, not a
   shared loopback IP (`127.0.0.1`) bucket.
2. 10 authenticated users running 100+ total Genie chat / MCP tool calls over loopback
   under default limits (and under tight per-user limits well below total volume)
   succeed without cross-user starvation or identity cross-talk.
3. A single abusive authenticated user still receives HTTP 429 RATE_LIMIT_EXCEEDED
   without reducing other users' quota.
4. Invalid, missing, malformed, or deleted-user requests are still rate-limited by
   trusted-proxy-aware client IP (ignoring spoofed X-Forwarded-For) without affecting
   legitimate authenticated users from the same IP.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.providers.base import (
    LLMMessage,
    LLMProvider,
    LLMResponse,
    LLMUsage,
    ToolCall,
    ToolDeclaration,
)
from app.core.config import Settings
from app.core.security import decode_and_verify_token
from app.main import create_app
from app.models.conversation import ToolAuditLog
from app.models.user import User
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR, TEST_JWT_SECRET


class _SingleToolSearchProvider(LLMProvider):
    """Issues two MCP tool calls per chat turn (`search_restaurants` + `view_cart`)."""

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def model_name(self) -> str:
        return "mock-mcp-isolation"

    def convert_tools(self, tools: list[ToolDeclaration] | tuple[ToolDeclaration, ...]) -> list[dict[str, Any]]:
        return [{"name": t.name, "description": t.description, "parameters": t.input_schema} for t in tools]

    async def generate(
        self,
        *,
        system_instruction: str,
        messages: list[LLMMessage] | tuple[LLMMessage, ...],
        tools: list[ToolDeclaration] | tuple[ToolDeclaration, ...],
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        _ = (system_instruction, tools, timeout_seconds)
        tool_results = [m for m in messages if m.role == "tool"]
        if len(tool_results) == 0:
            return LLMResponse(
                tool_calls=(
                    ToolCall(
                        id=f"s-{uuid.uuid4().hex[:8]}",
                        name="search_restaurants",
                        arguments={"city": "Bengaluru", "only_open": True},
                    ),
                    ToolCall(
                        id=f"c-{uuid.uuid4().hex[:8]}",
                        name="view_cart",
                        arguments={},
                    ),
                ),
                finish_reason="tool_calls",
                usage=LLMUsage(input_tokens=30, output_tokens=15),
                provider=self.provider_name,
                model=self.model_name,
            )
        return LLMResponse(
            text="Found open vegetarian restaurants in Bengaluru; your cart is currently empty.",
            finish_reason="stop",
            usage=LLMUsage(input_tokens=60, output_tokens=15),
            provider=self.provider_name,
            model=self.model_name,
        )


@asynccontextmanager
async def _mcp_test_app(
    test_db_url: str,
    *,
    mcp_rate_limit_requests: int = 300,
    provider: LLMProvider | None = None,
) -> AsyncIterator[tuple[Any, AsyncClient]]:
    app = create_app(
        Settings(
            database_url=test_db_url,
            jwt_secret=TEST_JWT_SECRET,
            environment="test",
            log_level="WARNING",
            enable_eval_token_endpoint=True,
            eval_token_ttl_minutes=120,
            mcp_rate_limit_requests=mcp_rate_limit_requests,
            mcp_rate_limit_window_seconds=60,
            trusted_proxy_ips="",
        )
    )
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
            timeout=60.0,
        ) as client:
            yield app, client
    finally:
        stop.set()
        await task


def _mcp_headers(token: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


async def test_ten_users_over_100_chat_and_mcp_requests_under_default_limits(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """10 users execute 100+ MCP/chat requests over loopback under default 300 req/min limit.

    Each chat turn triggers 5 HTTP `/mcp` calls (`initialize`, `notifications/initialized`,
    `tools/list`, `search_restaurants`, `view_cart`). With 10 users × 7 turns = 70 chat turns
    = 350 HTTP `/mcp` requests (exceeding the default 300/min single-IP threshold!).
    Under the old shared `mcp:ip:127.0.0.1` bucket this deterministically tripped 429;
    with per-user `mcp:user:{user_id}` keying all 350 requests succeed with strict user isolation.
    """
    await seed_dataset(db_session, DATASET_DIR)
    settings = Settings(database_url=test_db_url, jwt_secret=TEST_JWT_SECRET)

    async with _mcp_test_app(
        test_db_url,
        mcp_rate_limit_requests=300,  # Exact production default
        provider=_SingleToolSearchProvider(),
    ) as (_app, client):
        users: list[tuple[uuid.UUID, str, str]] = []
        for _ in range(10):
            tok_resp = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "city": "Bengaluru", "budget": 500},
            )
            assert tok_resp.status_code == 200
            token = tok_resp.json()["token"]
            uid = decode_and_verify_token(token, settings).user_id
            conv_resp = await client.post(
                "/api/conversations",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert conv_resp.status_code == 201
            users.append((uid, token, conv_resp.json()["id"]))

        async def _run_user_session(token: str, conv_id: str, user_idx: int) -> None:
            for turn in range(7):
                resp = await client.post(
                    "/api/chat/stream",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "conversation_id": conv_id,
                        "message": f"User {user_idx} turn {turn}: show veg options",
                    },
                )
                assert resp.status_code == 200, f"user={user_idx} turn={turn}: {resp.text}"
                assert '"status":"completed"' in resp.text
                assert "RATE_LIMIT_EXCEEDED" not in resp.text

        # 10 users × 7 turns × 5 MCP HTTP requests = 350 total `/mcp` calls (> 300 default!)
        # and 140 actual `tools/call` executions across 10 users over 127.0.0.1.
        await asyncio.gather(
            *(_run_user_session(tok, cid, idx) for idx, (_uid, tok, cid) in enumerate(users))
        )

        # Verify every user has exactly 14 audited MCP tool calls (7 search + 7 view_cart)
        # attributed solely to their own user_id (zero cross-user leakage).
        for uid, _tok, _cid in users:
            count = (
                await db_session.execute(
                    select(func.count(ToolAuditLog.id)).where(
                        ToolAuditLog.user_id == uid,
                        ToolAuditLog.channel == "mcp",
                        ToolAuditLog.outcome_code == "OK",
                    )
                )
            ).scalar_one()
            assert count == 14, f"Expected 14 OK MCP tool audits for user {uid}, got {count}"


async def test_single_abusive_user_gets_429_without_exhausting_other_users_quota(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Abusive user hits 429 on `mcp:user:{uid}` while 10 normal users remain unaffected."""
    await seed_dataset(db_session, DATASET_DIR)

    # Set per-user limit to 15 req/min; 10 normal users send 12 each = 120 requests (> 15!).
    async with _mcp_test_app(test_db_url, mcp_rate_limit_requests=15) as (_app, client):
        normal_tokens: list[str] = []
        for _ in range(10):
            r = await client.post(
                "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
            )
            assert r.status_code == 200
            normal_tokens.append(r.json()["token"])

        abusive_token = (
            await client.post(
                "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
            )
        ).json()["token"]

        tools_list_body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

        # 1. Abusive user exhausts their 15-request quota (even rotating spoofed XFF).
        for i in range(15):
            ok = await client.post(
                "/mcp",
                headers=_mcp_headers(abusive_token, {"X-Forwarded-For": f"10.0.0.{i + 1}"}),
                json=tools_list_body,
            )
            assert ok.status_code == 200, f"Request {i + 1} unexpectedly failed: {ok.status_code}"

        throttled = await client.post(
            "/mcp",
            headers=_mcp_headers(abusive_token, {"X-Forwarded-For": "198.51.100.77"}),
            json=tools_list_body,
        )
        assert throttled.status_code == 429
        assert throttled.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
        assert "retry-after" in {k.lower() for k in throttled.headers}

        # 2. All 10 other users on the exact same loopback IP complete 12 requests each (120 total).
        async def _burst_user(tok: str) -> None:
            for _ in range(12):
                resp = await client.post(
                    "/mcp",
                    headers=_mcp_headers(tok),
                    json=tools_list_body,
                )
                assert resp.status_code == 200, f"Normal user throttled: {resp.status_code} {resp.text}"

        await asyncio.gather(*(_burst_user(tok) for tok in normal_tokens))


async def test_unauthenticated_and_deleted_user_flood_rate_limited_by_ip_independently(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Invalid/unauthenticated requests hit IP-based 429 without blocking valid users."""
    _ = db_session
    settings = Settings(database_url=test_db_url, jwt_secret=TEST_JWT_SECRET)

    async with _mcp_test_app(test_db_url, mcp_rate_limit_requests=3) as (app, client):
        valid_token = (
            await client.post(
                "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
            )
        ).json()["token"]
        deleted_token = (
            await client.post(
                "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
            )
        ).json()["token"]
        deleted_uid = decode_and_verify_token(deleted_token, settings).user_id

        # Delete the second user in PostgreSQL while their JWT signature is still valid.
        async with app.state.session_factory() as s:
            await s.execute(delete(User).where(User.id == deleted_uid))
            await s.commit()

        rpc_body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

        # 1. Missing token, bad-signature token, and deleted-user token all consume
        #    the untrusted peer IP's `mcp:unauth:ip` bucket (ignoring spoofed XFF).
        r1 = await client.post(
            "/mcp",
            headers={"X-Forwarded-For": "1.1.1.1", "Accept": "application/json, text/event-stream"},
            json=rpc_body,
        )
        r2 = await client.post(
            "/mcp",
            headers=_mcp_headers("invalid.jwt.token", {"X-Forwarded-For": "2.2.2.2"}),
            json=rpc_body,
        )
        r3 = await client.post(
            "/mcp",
            headers=_mcp_headers(deleted_token, {"X-Forwarded-For": "3.3.3.3"}),
            json=rpc_body,
        )
        assert r1.status_code == 401
        assert r2.status_code == 401
        assert r3.status_code == 401

        # 4th invalid/unauthenticated request from same peer IP is blocked with 429!
        r4 = await client.post(
            "/mcp",
            headers={"X-Forwarded-For": "4.4.4.4", "Accept": "application/json, text/event-stream"},
            json=rpc_body,
        )
        assert r4.status_code == 429
        assert r4.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
        assert "retry-after" in {k.lower() for k in r4.headers}

        # 2. A legitimate authenticated user from the exact same peer IP is NOT blocked!
        r_valid = await client.post(
            "/mcp",
            headers=_mcp_headers(valid_token),
            json=rpc_body,
        )
        assert r_valid.status_code == 200
        assert json.loads(r_valid.text.split("data: ", 1)[1].splitlines()[0])["result"]["tools"]
