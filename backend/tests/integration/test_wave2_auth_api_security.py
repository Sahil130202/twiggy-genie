"""PostgreSQL 16 integration tests for Wave 2 Batch A (F-22, F-07, F-08).

Covers:
- F-22: Public OpenAPI docs disabled in production (/docs, /redoc, /openapi.json -> 404)
  and restrictive CORS methods/headers enforced.
- F-07: Argon2id offloaded off asyncio event loop; configurable per-IP and per-account
  rate limits on login/register and per-user limits on chat and order preview.
- F-08: Server-side JWT revocation via POST /api/auth/logout; revoked tokens rejected
  with 401 by BOTH REST endpoints and `/mcp` while distinct sibling sessions for the
  same user remain valid.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import os
import secrets
from typing import Any
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.providers import LLMResponse, MockLLMProvider
from app.core.config import Settings
from app.main import create_app
from app.seed.load_dataset import seed_dataset
from tests.conftest import DATASET_DIR, TEST_JWT_SECRET


@asynccontextmanager
async def _running_test_app(
    settings: Settings,
    *,
    provider: MockLLMProvider | None = None,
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
        ) as client:
            yield app, client
    finally:
        stop.set()
        await task


async def test_f22_production_disables_public_docs_and_restricts_cors(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Production hides /docs, /redoc, /openapi.json and forbids wildcard CORS methods/headers."""
    _ = db_session
    prod_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="production",
        jwt_secret=secrets.token_hex(32),
        cors_origins="https://genie.twiggy.example",
        rate_limit_backend="redis",
        redis_url=os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/0"),
        trusted_proxy_ips="172.28.0.20/32",
        log_level="WARNING",
    )
    async with _running_test_app(prod_settings) as (_app, client):
        for path in ("/docs", "/redoc", "/openapi.json"):
            resp = await client.get(path)
            assert resp.status_code == 404, f"Expected 404 for {path} in production, got {resp.status_code}"

        # Allowed CORS preflight
        preflight_ok = await client.options(
            "/api/auth/login",
            headers={
                "Origin": "https://genie.twiggy.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type, Authorization",
            },
        )
        assert preflight_ok.status_code == 200
        assert preflight_ok.headers.get("access-control-allow-origin") == "https://genie.twiggy.example"
        assert "*" not in (preflight_ok.headers.get("access-control-allow-methods") or "")

        # Disallowed arbitrary header rejected in preflight
        preflight_bad_hdr = await client.options(
            "/api/auth/login",
            headers={
                "Origin": "https://genie.twiggy.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-Arbitrary-Unlisted-Header",
            },
        )
        assert preflight_bad_hdr.status_code == 400

    # Non-production still serves OpenAPI docs cleanly.
    dev_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="development",
        jwt_secret=TEST_JWT_SECRET,
        log_level="WARNING",
    )
    async with _running_test_app(dev_settings) as (_app, client):
        assert (await client.get("/openapi.json")).status_code == 200


async def test_f07_argon2id_offloaded_and_auth_chat_preview_rate_limits_enforced(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Argon2id runs via asyncio.to_thread; login, register, chat, and preview limits enforce 429."""
    await seed_dataset(db_session, DATASET_DIR)

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        auth_register_ip_rate_limit_requests=2,
        auth_login_account_rate_limit_requests=2,
        auth_login_ip_rate_limit_requests=4,
        chat_user_rate_limit_requests=2,
        order_preview_user_rate_limit_requests=2,
        log_level="WARNING",
    )
    provider = MockLLMProvider([LLMResponse(text="Hello!"), LLMResponse(text="Hi again!")])

    to_thread_calls = 0
    real_to_thread = asyncio.to_thread

    async def _counting_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        nonlocal to_thread_calls
        to_thread_calls += 1
        return await real_to_thread(func, *args, **kwargs)

    async with _running_test_app(settings, provider=provider) as (_app, client):
        with patch("app.core.security.asyncio.to_thread", side_effect=_counting_to_thread):
            # 1. Register rate limit (2 allowed per IP, 3rd -> 429) + Argon2id offloaded.
            r1 = await client.post(
                "/api/auth/register",
                json={
                    "full_name": "User One",
                    "email": "user1@example.com",
                    "password": "StrongPassword123",
                    "city": "Bengaluru",
                    "diet": "veg",
                },
            )
            r2 = await client.post(
                "/api/auth/register",
                json={
                    "full_name": "User Two",
                    "email": "user2@example.com",
                    "password": "StrongPassword123",
                    "city": "Bengaluru",
                    "diet": "veg",
                },
            )
            r3 = await client.post(
                "/api/auth/register",
                json={
                    "full_name": "User Three",
                    "email": "user3@example.com",
                    "password": "StrongPassword123",
                    "city": "Bengaluru",
                    "diet": "veg",
                },
            )
            assert r1.status_code == 201
            assert r2.status_code == 201
            assert r3.status_code == 429
            assert r3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
            assert to_thread_calls >= 2

            # 2. Login per-account rate limit (2 per email, 3rd -> 429 even with spoofed XFF).
            l1 = await client.post(
                "/api/auth/login",
                json={"email": "user1@example.com", "password": "WrongPassword123"},
                headers={"X-Forwarded-For": "1.1.1.1"},
            )
            l2 = await client.post(
                "/api/auth/login",
                json={"email": "USER1@example.com", "password": "StrongPassword123"},
                headers={"X-Forwarded-For": "2.2.2.2"},
            )
            l3 = await client.post(
                "/api/auth/login",
                json={"email": "user1@example.com", "password": "StrongPassword123"},
                headers={"X-Forwarded-For": "3.3.3.3"},
            )
            assert l1.status_code == 401
            assert l2.status_code == 200
            assert l3.status_code == 429
            assert l3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
            assert to_thread_calls >= 4

            # Login per-IP limit hits on 5th overall attempt across a different account.
            l4 = await client.post(
                "/api/auth/login",
                json={"email": "user2@example.com", "password": "StrongPassword123"},
            )
            l5 = await client.post(
                "/api/auth/login",
                json={"email": "user2@example.com", "password": "StrongPassword123"},
            )
            assert l4.status_code == 200
            assert l5.status_code == 429

        tok1 = r1.json()["access_token"]
        tok2 = r2.json()["access_token"]
        h1 = {"Authorization": f"Bearer {tok1}"}
        h2 = {"Authorization": f"Bearer {tok2}"}

        # 3. Per-user chat rate limit (2 per user, 3rd -> 429; user2 unaffected).
        c1 = await client.post("/api/chat/stream", headers=h1, json={"message": "Hi 1"})
        c2 = await client.post("/api/chat/stream", headers=h1, json={"message": "Hi 2"})
        c3 = await client.post("/api/chat/stream", headers=h1, json={"message": "Hi 3"})
        assert c1.status_code == 200
        assert c2.status_code == 200
        assert c3.status_code == 429
        assert c3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"

        # 4. Per-user order preview rate limit (2 per user, 3rd -> 429; user2 unaffected).
        assert (
            await client.post("/api/cart/items", headers=h1, json={"dish_id": "D2114", "quantity": 1})
        ).status_code == 200
        assert (
            await client.post("/api/cart/items", headers=h2, json={"dish_id": "D2114", "quantity": 1})
        ).status_code == 200

        p1 = await client.post("/api/orders/preview", headers=h1, json={})
        p2 = await client.post("/api/orders/preview", headers=h1, json={})
        p3 = await client.post("/api/orders/preview", headers=h1, json={})
        p_u2 = await client.post("/api/orders/preview", headers=h2, json={})
        assert p1.status_code == 200
        assert p2.status_code == 200
        assert p3.status_code == 429
        assert p3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
        assert p_u2.status_code == 200


async def test_f08_backend_logout_revokes_jwt_across_rest_and_mcp_while_preserving_sibling_session(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """POST /api/auth/logout revokes the exact JWT jti across REST and /mcp immediately."""
    await seed_dataset(db_session, DATASET_DIR)

    # Register (Session 1) + Login (Session 2) for the same user.
    reg = await api_client.post(
        "/api/auth/register",
        json={
            "full_name": "Revoke Tester",
            "email": "revoke.tester@example.com",
            "password": "StrongPassword123",
            "city": "Bengaluru",
            "diet": "veg",
        },
    )
    assert reg.status_code == 201
    token_session_1 = reg.json()["access_token"]

    login = await api_client.post(
        "/api/auth/login",
        json={"email": "revoke.tester@example.com", "password": "StrongPassword123"},
    )
    assert login.status_code == 200
    token_session_2 = login.json()["access_token"]
    assert token_session_1 != token_session_2

    h1 = {"Authorization": f"Bearer {token_session_1}"}
    h2 = {"Authorization": f"Bearer {token_session_2}"}
    mcp_body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    mcp_accept = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

    # Before logout: Session 1 works on both REST and /mcp.
    assert (await api_client.get("/api/auth/me", headers=h1)).status_code == 200
    assert (
        await api_client.post("/mcp", headers={**h1, **mcp_accept}, json=mcp_body)
    ).status_code == 200

    # Logout Session 1 -> revokes Session 1's jti in PostgreSQL.
    out = await api_client.post("/api/auth/logout", headers=h1)
    assert out.status_code == 200
    assert out.json() == {"logged_out": True}

    # After logout: Session 1 is rejected with 401 across REST, SSE chat, logout replay, AND /mcp!
    assert (await api_client.get("/api/auth/me", headers=h1)).status_code == 401
    assert (await api_client.get("/api/profile", headers=h1)).status_code == 401
    assert (await api_client.get("/api/cart", headers=h1)).status_code == 401
    assert (
        await api_client.post("/api/chat/stream", headers=h1, json={"message": "hello"})
    ).status_code == 401
    assert (await api_client.post("/api/auth/logout", headers=h1)).status_code == 401
    assert (
        await api_client.post("/mcp", headers={**h1, **mcp_accept}, json=mcp_body)
    ).status_code == 401

    # Sibling Session 2 (different jti) remains completely valid on REST and /mcp!
    assert (await api_client.get("/api/auth/me", headers=h2)).status_code == 200
    assert (
        await api_client.post("/mcp", headers={**h2, **mcp_accept}, json=mcp_body)
    ).status_code == 200
