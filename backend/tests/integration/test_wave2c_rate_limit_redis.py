"""Integration & failure-mode tests for F-09 (Redis atomic Lua rate limiting & bounded fallback).

Covers:
1. Bounded in-memory fallback LRU/TTL eviction (`len(_buckets) <= max_keys`).
2. Two independent FastAPI application instances sharing ONE real Redis 7 instance
   enforcing a combined atomic sliding-window limit using Redis server `TIME` with
   automatic key TTL (`PTTL > 0`).
3. Redis authentication failure (wrong password):
   - Production default `fail_closed` -> HTTP 503 `RATE_LIMITER_UNAVAILABLE`, `/readyz` 503, `/livez` 200.
   - Explicit `fallback_local` -> degrades to bounded per-worker local throttling, logs
     `degraded_rate_limit_protection`, `/readyz` 503, `/livez` 200.
4. Redis socket timeout -> `fail_closed` 503 vs `fallback_local` degraded fallback.
5. Redis restart recovery (client reconnects cleanly and resumes atomic limiting).
6. Startup misconfiguration check when `RATE_LIMIT_BACKEND=redis` without `REDIS_URL`.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
import os
import subprocess
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.core.rate_limit import (
    RedisSlidingWindowRateLimiter,
    SlidingWindowRateLimiter,
    build_redis_client,
)
from app.main import create_app
from tests.conftest import TEST_JWT_SECRET

TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "")
TEST_REDIS_CONTAINER = os.environ.get("TEST_REDIS_CONTAINER", "")


@asynccontextmanager
async def _running_app(settings: Settings) -> AsyncIterator[tuple[Any, AsyncClient]]:
    app = create_app(settings)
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
            timeout=15.0,
        ) as client:
            yield app, client
    finally:
        stop.set()
        await task


def test_f09_bounded_local_fallback_evicts_expired_and_caps_memory() -> None:
    """In-memory SlidingWindowRateLimiter never grows beyond max_keys and prunes expired keys."""
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=10, max_keys=5)
    for i in range(50):
        limiter.check_or_raise(f"ip:{i}", now=100.0 + i * 0.01)
    assert limiter.tracked_key_count <= 5

    # Advance past window so all old keys expire; next insertion prunes stale buckets.
    limiter.check_or_raise("ip:fresh", now=200.0)
    assert limiter.tracked_key_count == 1


async def test_f09_redis_backend_without_url_fails_startup_fast(test_db_url: str) -> None:
    """Explicit RATE_LIMIT_BACKEND=redis without REDIS_URL fails fast at startup."""
    app = create_app(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=test_db_url,
            environment="production",
            jwt_secret="f3a9d71b4e82c05691a4f7e2b3d8c6a109e5427f8c3a6b1d9e0f2a4c7b8e1d35",
            rate_limit_backend="redis",
            redis_url="",
            log_level="WARNING",
        )
    )
    with pytest.raises(AppError) as exc_info:
        async with app.router.lifespan_context(app):
            pass  # pragma: no cover
    assert exc_info.value.status_code == 500
    assert exc_info.value.code == "SERVER_MISCONFIGURED"


@pytest.mark.skipif(not TEST_REDIS_URL, reason="Set TEST_REDIS_URL to run live Redis 7 multi-worker tests.")
async def test_f09_two_independent_app_instances_share_atomic_redis_limit_and_ttl(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Two independent FastAPI app instances share one Redis 7 bucket with automatic PEXPIRE TTL."""
    _ = db_session
    redis_obs = build_redis_client(TEST_REDIS_URL)
    try:
        await redis_obs.flushdb()

        settings_a = Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=test_db_url,
            environment="test",
            jwt_secret=TEST_JWT_SECRET,
            rate_limit_backend="redis",
            redis_url=TEST_REDIS_URL,
            rate_limit_redis_failure_mode="fail_closed",
            eval_token_rate_limit_requests=6,
            eval_token_rate_limit_window_seconds=30,
            log_level="WARNING",
        )
        settings_b = Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=test_db_url,
            environment="test",
            jwt_secret=TEST_JWT_SECRET,
            rate_limit_backend="redis",
            redis_url=TEST_REDIS_URL,
            rate_limit_redis_failure_mode="fail_closed",
            eval_token_rate_limit_requests=6,
            eval_token_rate_limit_window_seconds=30,
            log_level="WARNING",
        )

        async with _running_app(settings_a) as (_app_a, client_a), _running_app(
            settings_b
        ) as (_app_b, client_b):
            # Both instances report /livez 200 and /readyz 200 with redis connected.
            assert (await client_a.get("/livez")).status_code == 200
            ready = await client_a.get("/readyz")
            assert ready.status_code == 200
            assert ready.json()["redis"]["status"] == "connected"

            # Fire 10 concurrent requests split evenly (5 to Worker A, 5 to Worker B)
            # against a shared limit of 6 -> MUST yield exactly 6 x 200 and 4 x 429!
            async def _hit(c: AsyncClient) -> int:
                r = await c.post(
                    "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
                )
                return r.status_code

            statuses = await asyncio.gather(
                *(_hit(client_a) for _ in range(5)),
                *(_hit(client_b) for _ in range(5)),
            )
            assert statuses.count(200) == 6, f"Expected exactly 6 allowed across 2 workers, got {statuses}"
            assert statuses.count(429) == 4, f"Expected exactly 4 throttled across 2 workers, got {statuses}"

            # Verify automatic key TTL is set on Redis sorted-set key.
            keys = await redis_obs.keys("twiggy:rl:eval:*")
            assert len(keys) == 1
            pttl = await redis_obs.pttl(keys[0])
            assert 1000 <= pttl <= 32_000
    finally:
        await redis_obs.aclose()


@pytest.mark.skipif(not TEST_REDIS_URL, reason="Set TEST_REDIS_URL to run live Redis 7 auth/timeout tests.")
async def test_f09_redis_auth_failure_and_timeout_fail_closed_vs_fallback_local(
    test_db_url: str,
    db_session: AsyncSession,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Auth failure and timeout honor fail_closed (503) vs fallback_local (degraded warning); /livez stays 200."""
    _ = db_session
    # Construct wrong-password URL targeting the same Redis host/port.
    # TEST_REDIS_URL looks like redis://:correctpass@127.0.0.1:56379/0
    host_part = TEST_REDIS_URL.split("@", 1)[-1]
    bad_auth_url = f"redis://:definitely-wrong-password@{host_part}"

    # 1. Production default: fail_closed -> 503 RATE_LIMITER_UNAVAILABLE, /readyz 503, /livez 200.
    fail_closed_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        rate_limit_backend="redis",
        redis_url=bad_auth_url,
        rate_limit_redis_failure_mode="fail_closed",
        log_level="WARNING",
    )
    async with _running_app(fail_closed_settings) as (_app, client):
        assert (await client.get("/livez")).status_code == 200
        ready = await client.get("/readyz")
        assert ready.status_code == 503
        assert ready.json()["redis"]["status"] == "disconnected"

        resp = await client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
        )
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "RATE_LIMITER_UNAVAILABLE"

    # 2. Explicit fallback_local -> degrades to bounded local throttling & logs degraded warning.
    fallback_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        rate_limit_backend="redis",
        redis_url=bad_auth_url,
        rate_limit_redis_failure_mode="fallback_local",
        eval_token_rate_limit_requests=2,
        log_level="WARNING",
    )
    capsys.readouterr()
    async with _running_app(fallback_settings) as (_app, client):
        assert (await client.get("/livez")).status_code == 200
        assert (await client.get("/readyz")).status_code == 503

        r1 = await client.post("/api/eval/token", json={"diet": "veg", "city": "Bengaluru"})
        r2 = await client.post("/api/eval/token", json={"diet": "veg", "city": "Bengaluru"})
        r3 = await client.post("/api/eval/token", json={"diet": "veg", "city": "Bengaluru"})
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429
    captured = capsys.readouterr().out
    assert "degraded_rate_limit_protection" in captured

    # 3. Simulated Redis socket timeout against both failure modes.
    class _TimeoutScript:
        async def __call__(self, *args: Any, **kwargs: Any) -> Any:
            raise TimeoutError("Redis socket read timed out")

    dummy_redis: Any = type("_DummyRedis", (), {"register_script": lambda self, _s: _TimeoutScript()})()
    fc_lim = RedisSlidingWindowRateLimiter(
        redis_client=dummy_redis,
        namespace="timeout_fc",
        max_requests=1,
        window_seconds=60,
        failure_mode="fail_closed",
    )
    with pytest.raises(AppError) as exc_to:
        await fc_lim.check_or_raise_async("k1")
    assert exc_to.value.status_code == 503
    assert exc_to.value.code == "RATE_LIMITER_UNAVAILABLE"

    fb_lim = RedisSlidingWindowRateLimiter(
        redis_client=dummy_redis,
        namespace="timeout_fb",
        max_requests=1,
        window_seconds=60,
        failure_mode="fallback_local",
    )
    await fb_lim.check_or_raise_async("k1")
    with pytest.raises(AppError) as exc_429:
        await fb_lim.check_or_raise_async("k1")
    assert exc_429.value.status_code == 429


@pytest.mark.skipif(
    not (TEST_REDIS_URL and TEST_REDIS_CONTAINER),
    reason="Set TEST_REDIS_URL and TEST_REDIS_CONTAINER to test live Redis container restart recovery.",
)
async def test_f09_redis_restart_recovery_resumes_rate_limiting(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """After a real Redis container restart, the rate limiter reconnects and enforces limits."""
    _ = db_session
    r_flush = build_redis_client(TEST_REDIS_URL)
    try:
        await r_flush.flushdb()
    finally:
        await r_flush.aclose()

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        rate_limit_backend="redis",
        redis_url=TEST_REDIS_URL,
        rate_limit_redis_failure_mode="fail_closed",
        eval_token_rate_limit_requests=2,
        eval_token_rate_limit_window_seconds=60,
        trusted_proxy_ips="127.0.0.1",
        log_level="WARNING",
    )
    async with _running_app(settings) as (_app, client):
        # Healthy before restart: 1 request on IP .10
        assert (await client.get("/readyz")).status_code == 200
        assert (
            await client.post(
                "/api/eval/token",
                json={"diet": "veg", "city": "Bengaluru"},
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
        ).status_code == 200

        # Restart Redis container cleanly (drops connections & Lua script cache)
        subprocess.run(
            ["docker", "restart", TEST_REDIS_CONTAINER],
            check=True,
            capture_output=True,
            timeout=30,
        )
        # Wait briefly for Redis to accept connections again
        for _ in range(25):
            r = await client.get("/readyz")
            if r.status_code == 200:
                break
            await asyncio.sleep(0.2)
        assert (await client.get("/readyz")).status_code == 200

        # Limiter reconnects cleanly (re-uploads Lua after NOSCRIPT) and enforces exact 2-request window on fresh IP .20
        r1 = await client.post(
            "/api/eval/token",
            json={"diet": "veg", "city": "Bengaluru"},
            headers={"X-Forwarded-For": "203.0.113.20"},
        )
        r2 = await client.post(
            "/api/eval/token",
            json={"diet": "veg", "city": "Bengaluru"},
            headers={"X-Forwarded-For": "203.0.113.20"},
        )
        r3 = await client.post(
            "/api/eval/token",
            json={"diet": "veg", "city": "Bengaluru"},
            headers={"X-Forwarded-For": "203.0.113.20"},
        )
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429
