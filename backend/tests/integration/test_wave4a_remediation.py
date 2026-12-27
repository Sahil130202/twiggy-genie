"""Wave 4A targeted security & reliability remediation regression tests (A-01 through A-12)."""

import asyncio
from datetime import datetime, timedelta, timezone
import io
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest
from redis.exceptions import ReadOnlyError

from app.agent.providers.base import LLMProviderError, redact_secrets
from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import JsonLogFormatter, redact_log_text
from app.core.rate_limit import (
    _REDIS_SLIDING_WINDOW_LUA,
    build_redis_client,
    check_redis_write_readiness,
)
from app.main import create_app
from app.mcp_server.audit import sanitize_tool_args
from app.services.backup_crypto import encrypt_stream, sha256_file, sign_backup_manifest
import app.services.offsite_backup as offsite_mod
from app.services.offsite_backup import prune_offsite_backups

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "infra" / "scripts"
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "")


def _parse_prometheus_text(body: str) -> dict[str, float]:
    metrics: dict[str, float] = {}
    for line in body.splitlines():
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#"):
            continue
        parts = cleaned.split()
        if len(parts) == 2:
            metrics[parts[0]] = float(parts[1])
    return metrics


# ==============================================================================
# A-01 & A-05: Redis 7 Lua #!lua OOM Fail-Closed & Zero Active-Bucket Eviction
# ==============================================================================


async def test_a01_a05_redis_lua_shebang_noeviction_oom_fail_closed_and_no_bucket_eviction(
    test_db_url: str,
) -> None:
    """Lua script carries #!lua (no allow-oom/no-writes), enforces OOM 503 under noeviction, never evicts active buckets, and /readyz detects OOM."""
    first_line = _REDIS_SLIDING_WINDOW_LUA.splitlines()[0].strip()
    assert first_line == "#!lua"
    assert "allow-oom" not in first_line
    assert "no-writes" not in first_line

    container_name = f"twiggy-w4a-noevict-{os.getpid()}"
    redis_pass = "w4a_noevict_pass_123"
    port = 56411
    subprocess.run(["docker", "rm", "-f", container_name], capture_output=True)
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container_name,
            "-p",
            f"127.0.0.1:{port}:6379",
            "redis:7-alpine",
            "redis-server",
            "--requirepass",
            redis_pass,
            "--maxmemory",
            "1500kb",
            "--maxmemory-policy",
            "noeviction",
            "--save",
            "",
            "--appendonly",
            "no",
        ],
        check=True,
        capture_output=True,
    )
    try:
        redis_url = f"redis://:{redis_pass}@127.0.0.1:{port}/0"
        obs = build_redis_client(redis_url, socket_timeout_seconds=2.0)
        for _ in range(30):
            try:
                if await obs.ping():
                    break
            except Exception:
                await asyncio.sleep(0.1)

        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            environment="production",
            database_url=test_db_url,
            jwt_secret=secrets.token_hex(32),
            rate_limit_backend="redis",
            redis_url=redis_url,
            rate_limit_redis_failure_mode="fail_closed",
            trusted_proxy_ips="127.0.0.1/32",
            auth_login_ip_rate_limit_requests=2,
            auth_login_account_rate_limit_requests=100,
            metrics_bearer_token=secrets.token_hex(32),
            log_level="WARNING",
        )
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app, client=("127.0.0.1", 50000)),
                base_url="http://testserver",
            ) as api:
                # 1. Healthy baseline: /readyz 200 write_ready=True and zero probe keys left behind.
                r_healthy = await api.get("/readyz")
                assert r_healthy.status_code == 200
                assert r_healthy.json()["redis"]["write_ready"] is True
                assert r_healthy.json()["redis"]["maxmemory_policy"] == "noeviction"
                leftover_probes = await obs.keys("twiggy:health:probe:*")
                assert leftover_probes == []

                # 2. Active user hits 429 on 3rd login attempt.
                for _ in range(2):
                    r = await api.post(
                        "/api/auth/login",
                        json={"email": "victim@example.com", "password": "WrongPassword1"},
                        headers={"X-Forwarded-For": "203.0.113.55"},
                    )
                    assert r.status_code == 401
                r_429 = await api.post(
                    "/api/auth/login",
                    json={"email": "victim@example.com", "password": "WrongPassword1"},
                    headers={"X-Forwarded-For": "203.0.113.55"},
                )
                assert r_429.status_code == 429

                # 3. Flood Redis to exact maxmemory OOM under noeviction.
                for i in range(600):
                    try:
                        await obs.set(f"flood:big:{i}", "F" * 4096, ex=300)
                    except Exception:
                        break
                for i in range(600):
                    try:
                        await obs.set(f"flood:small:{i}", "S" * 128, ex=300)
                    except Exception:
                        break

                # Active bucket MUST still exist and evicted_keys MUST be 0 (cannot bypass via eviction!).
                stats = await obs.info("stats")
                assert int(stats["evicted_keys"]) == 0
                assert await obs.exists("twiggy:rl:login_ip:login:ip:203.0.113.55") == 1

                # 4. Rate-limited HTTP endpoint MUST fail closed with 503 on Redis OOM!
                r_oom = await api.post(
                    "/api/auth/login",
                    json={"email": "new@example.com", "password": "WrongPassword1"},
                    headers={"X-Forwarded-For": "203.0.113.99"},
                )
                assert r_oom.status_code == 503
                assert r_oom.json()["error"]["code"] == "RATE_LIMITER_UNAVAILABLE"

                # 5. /readyz MUST detect OOM (503 reason="oom") while /livez stays 200!
                r_ready_oom = await api.get("/readyz")
                assert r_ready_oom.status_code == 503
                assert r_ready_oom.json()["redis"]["write_ready"] is False
                assert r_ready_oom.json()["redis"]["reason"] == "oom"
                assert (await api.get("/livez")).status_code == 200

                # 6. Clear flood keys -> recovery! /readyz returns 200 and victim bucket STILL enforces 429!
                flood_keys = await obs.keys("flood:*")
                if flood_keys:
                    await obs.delete(*flood_keys)
                assert (await api.get("/readyz")).status_code == 200
                r_still_429 = await api.post(
                    "/api/auth/login",
                    json={"email": "victim@example.com", "password": "WrongPassword1"},
                    headers={"X-Forwarded-For": "203.0.113.55"},
                )
                assert r_still_429.status_code == 429
        await obs.aclose()
    finally:
        subprocess.run(["docker", "stop", container_name], capture_output=True)


# ==============================================================================
# A-04: /readyz Detects READONLY Redis Replica While /livez Stays Alive
# ==============================================================================


async def test_a04_readyz_detects_readonly_redis_replica_while_livez_stays_alive(
    test_db_url: str,
) -> None:
    """/readyz write probe rejects READONLY replica states with 503 reason='readonly' while /livez returns 200."""
    fake_readonly_redis = AsyncMock()
    fake_readonly_redis.ping = AsyncMock(return_value=True)
    fake_readonly_redis.set = AsyncMock(
        side_effect=ReadOnlyError("READONLY You can't write against a read only replica.")
    )
    fake_readonly_redis.delete = AsyncMock(return_value=0)
    fake_readonly_redis.info = AsyncMock(return_value={})

    ok, latency, reason = await check_redis_write_readiness(fake_readonly_redis)
    assert ok is False
    assert latency is None
    assert reason == "readonly"

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="development",
        database_url=test_db_url,
        jwt_secret=secrets.token_hex(32),
        rate_limit_backend="memory",
        log_level="WARNING",
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        app.state.redis_client = fake_readonly_redis
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as api:
            assert (await api.get("/livez")).status_code == 200
            ready = await api.get("/readyz")
            assert ready.status_code == 503
            assert ready.json()["redis"]["write_ready"] is False
            assert ready.json()["redis"]["reason"] == "readonly"
            assert "replica" not in ready.text.lower()
            app.state.redis_client = None


# ==============================================================================
# A-02 & A-08: Multi-Replica Prometheus Scrape Aggregation & Production Auth Gate
# ==============================================================================


@pytest.mark.skipif(not TEST_REDIS_URL, reason="Set TEST_REDIS_URL to run live Redis metrics tests.")
async def test_a02_a08_multi_replica_metrics_aggregation_and_production_metrics_gate(
    test_db_url: str,
) -> None:
    """Two independent single-worker replicas report consistent monotonic Prometheus counters whose sum equals exact totals; production disables /metrics without METRICS_BEARER_TOKEN."""
    redis_obs = build_redis_client(TEST_REDIS_URL)
    await redis_obs.flushdb()
    try:
        # 1. A-08: Production with empty METRICS_BEARER_TOKEN disables /metrics (404).
        prod_no_metrics_tok = create_app(
            Settings(
                _env_file=None,  # type: ignore[call-arg]
                environment="production",
                database_url=test_db_url,
                jwt_secret=secrets.token_hex(32),
                rate_limit_backend="redis",
                redis_url=TEST_REDIS_URL,
                rate_limit_redis_failure_mode="fail_closed",
                trusted_proxy_ips="172.28.0.20/32",
                metrics_bearer_token="",
                log_level="WARNING",
            )
        )
        async with prod_no_metrics_tok.router.lifespan_context(prod_no_metrics_tok):
            async with AsyncClient(
                transport=ASGITransport(app=prod_no_metrics_tok),
                base_url="http://testserver",
            ) as api_disabled:
                assert (await api_disabled.get("/metrics")).status_code == 404

        # 2. A-02 + A-08: Two horizontal replicas with strong METRICS_BEARER_TOKEN.
        metrics_token = secrets.token_hex(32)
        shared_cfg = dict(
            _env_file=None,
            environment="production",
            database_url=test_db_url,
            jwt_secret=secrets.token_hex(32),
            rate_limit_backend="redis",
            redis_url=TEST_REDIS_URL,
            rate_limit_redis_failure_mode="fail_closed",
            trusted_proxy_ips="172.28.0.20/32",
            auth_login_ip_rate_limit_requests=3,
            auth_login_account_rate_limit_requests=50,
            metrics_bearer_token=metrics_token,
            log_level="WARNING",
        )
        replica_1 = create_app(Settings(**shared_cfg))  # type: ignore[arg-type]
        replica_2 = create_app(Settings(**shared_cfg))  # type: ignore[arg-type]

        async with (
            replica_1.router.lifespan_context(replica_1),
            replica_2.router.lifespan_context(replica_2),
        ):
            async with (
                AsyncClient(
                    transport=ASGITransport(app=replica_1, client=("172.28.0.20", 40001)),
                    base_url="http://replica-1",
                ) as c1,
                AsyncClient(
                    transport=ASGITransport(app=replica_2, client=("172.28.0.20", 40002)),
                    base_url="http://replica-2",
                ) as c2,
            ):
                # Unauthenticated / wrong-token /metrics rejected with 401.
                assert (await c1.get("/metrics")).status_code == 401
                assert (
                    await c1.get("/metrics", headers={"Authorization": "Bearer wrong"})
                ).status_code == 401

                # Distribute 5 login attempts for the SAME client IP across replica 1 (3) and replica 2 (2).
                # Shared Redis limit = 3 -> 3 allowed (each hits ip+acct = 6 allowed checks) and 2 rejected with 429!
                statuses: list[int] = []
                for idx, client in enumerate((c1, c2, c1, c2, c1)):
                    res = await client.post(
                        "/api/auth/login",
                        json={"email": f"u{idx}@example.com", "password": "WrongPassword1"},
                        headers={"X-Forwarded-For": "198.51.100.77"},
                    )
                    statuses.append(res.status_code)
                assert statuses == [401, 401, 401, 429, 429]

                # Scrape both horizontal replicas and verify Prometheus sum() matches exact totals!
                auth_hdr = {"Authorization": f"Bearer {metrics_token}"}
                m1 = _parse_prometheus_text((await c1.get("/metrics", headers=auth_hdr)).text)
                m2 = _parse_prometheus_text((await c2.get("/metrics", headers=auth_hdr)).text)

                assert m1["twiggy_redis_up"] == 1.0
                assert m2["twiggy_redis_up"] == 1.0
                # 3 requests passed both ip + acct limiters = 6 allowed checks across the two replicas.
                assert (
                    m1["twiggy_rate_limiter_requests_allowed_total"]
                    + m2["twiggy_rate_limiter_requests_allowed_total"]
                ) == 6.0
                assert (
                    m1["twiggy_rate_limiter_requests_rejected_429_total"]
                    + m2["twiggy_rate_limiter_requests_rejected_429_total"]
                ) == 2.0
    finally:
        await redis_obs.flushdb()
        await redis_obs.aclose()


# ==============================================================================
# A-03 & A-12: Production Startup Guards & BFF Proxy Client-IP Isolation
# ==============================================================================


@pytest.mark.skipif(not TEST_REDIS_URL, reason="Set TEST_REDIS_URL to run live proxy isolation tests.")
async def test_a03_production_startup_validation_and_bff_client_ip_isolation(
    test_db_url: str,
) -> None:
    """Production rejects empty/wildcard TRUSTED_PROXY_IPS, local fallback, and mock LLM; trusted BFF isolates distinct client IPs and blocks spoofed X-Forwarded-For."""
    valid_jwt = secrets.token_hex(32)

    # 1. Production startup MUST reject each insecure misconfiguration.
    bad_configs = [
        {"trusted_proxy_ips": ""},
        {"trusted_proxy_ips": "0.0.0.0/0"},
        {"trusted_proxy_ips": "::/0"},
        {"rate_limit_backend": "memory", "redis_url": ""},
        {"rate_limit_redis_failure_mode": "fallback_local"},
        {"llm_provider": "mock"},
        {"metrics_bearer_token": "short-weak-token"},
    ]
    for override in bad_configs:
        cfg = dict(
            _env_file=None,
            environment="production",
            database_url=test_db_url,
            jwt_secret=valid_jwt,
            rate_limit_backend="redis",
            redis_url=TEST_REDIS_URL,
            rate_limit_redis_failure_mode="fail_closed",
            trusted_proxy_ips="172.28.0.20/32",
            llm_provider="gemini",
            log_level="WARNING",
        )
        cfg.update(override)
        bad_app = create_app(Settings(**cfg))  # type: ignore[arg-type]
        with pytest.raises(AppError) as exc_info:
            async with bad_app.router.lifespan_context(bad_app):
                pass
        assert exc_info.value.code == "SERVER_MISCONFIGURED", override

    # 2. Trusted BFF (172.28.0.20) isolates two distinct client IPs and prevents XFF spoofing!
    redis_obs = build_redis_client(TEST_REDIS_URL)
    await redis_obs.flushdb()
    try:
        prod_app = create_app(
            Settings(
                _env_file=None,  # type: ignore[call-arg]
                environment="production",
                database_url=test_db_url,
                jwt_secret=valid_jwt,
                rate_limit_backend="redis",
                redis_url=TEST_REDIS_URL,
                rate_limit_redis_failure_mode="fail_closed",
                trusted_proxy_ips="172.28.0.20/32",
                auth_login_ip_rate_limit_requests=2,
                auth_login_account_rate_limit_requests=50,
                log_level="WARNING",
            )
        )
        async with prod_app.router.lifespan_context(prod_app):
            # Behind trusted BFF container IP 172.28.0.20
            async with AsyncClient(
                transport=ASGITransport(app=prod_app, client=("172.28.0.20", 51000)),
                base_url="http://backend",
            ) as from_bff:
                # User A (203.0.113.10) exhausts 2/2 limit -> 3rd gets 429.
                for _ in range(2):
                    r = await from_bff.post(
                        "/api/auth/login",
                        json={"email": "a@example.com", "password": "WrongPassword1"},
                        headers={"X-Forwarded-For": "203.0.113.10"},
                    )
                    assert r.status_code == 401
                assert (
                    await from_bff.post(
                        "/api/auth/login",
                        json={"email": "a@example.com", "password": "WrongPassword1"},
                        headers={"X-Forwarded-For": "203.0.113.10"},
                    )
                ).status_code == 429

                # Spoofing a fake left-hand hop (`1.2.3.4, 203.0.113.10`) STILL resolves right-to-left to 203.0.113.10 -> 429!
                assert (
                    await from_bff.post(
                        "/api/auth/login",
                        json={"email": "a@example.com", "password": "WrongPassword1"},
                        headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.10"},
                    )
                ).status_code == 429

                # User B (203.0.113.20) behind the exact same BFF container has its own clean bucket -> 401 (not 429)!
                assert (
                    await from_bff.post(
                        "/api/auth/login",
                        json={"email": "b@example.com", "password": "WrongPassword1"},
                        headers={"X-Forwarded-For": "203.0.113.20"},
                    )
                ).status_code == 401

            # Direct request from UNTRUSTED peer (198.51.100.99) rotating spoofed XFF headers MUST NOT bypass its IP limit!
            async with AsyncClient(
                transport=ASGITransport(app=prod_app, client=("198.51.100.99", 52000)),
                base_url="http://backend",
            ) as from_untrusted:
                for fake_ip in ("192.0.2.1", "192.0.2.2"):
                    r = await from_untrusted.post(
                        "/api/auth/login",
                        json={"email": "c@example.com", "password": "WrongPassword1"},
                        headers={"X-Forwarded-For": fake_ip},
                    )
                    assert r.status_code == 401
                # 3rd attempt with a brand-new spoofed XFF STILL hits 429 on 198.51.100.99!
                assert (
                    await from_untrusted.post(
                        "/api/auth/login",
                        json={"email": "c@example.com", "password": "WrongPassword1"},
                        headers={"X-Forwarded-For": "192.0.2.3"},
                    )
                ).status_code == 429
    finally:
        await redis_obs.flushdb()
        await redis_obs.aclose()


# ==============================================================================
# A-06: Cloud Off-Site Retention Verification (Mocked S3 & GCS CLI)
# ==============================================================================


@pytest.mark.parametrize("scheme", ["s3", "gs"])
def test_a06_cloud_offsite_pruning_verifies_manifest_sha256_gcm_and_timestamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scheme: str,
) -> None:
    """Cloud s3:// and gs:// retention verifies manifests, SHA-256, and full AES-256-GCM tags, orders by uploaded_at, and never prunes verified backups for corrupt objects."""
    bucket_dir = tmp_path / f"mock_{scheme}_bucket"
    bucket_dir.mkdir(parents=True)
    passphrase = "wave4a-cloud-retention-test-passphrase-2026"
    base_uri = f"{scheme}://twiggy-mock-bucket/prod"

    def _create_backup(name: str, uploaded_at: datetime, *, corrupt: bool = False, write_manifest: bool = True) -> None:
        arc = bucket_dir / name
        buf = io.BytesIO()
        plaintext = f"dump-payload-{name}".encode() * 200
        encrypt_stream(
            io.BytesIO(plaintext),
            buf,
            passphrase,
            key_id="prod-2026-q4",
            format_version=2,
        )
        raw = bytearray(buf.getvalue())
        if corrupt:
            raw[-5] ^= 0xFF
        arc.write_bytes(bytes(raw))
        if write_manifest:
            manifest = sign_backup_manifest(
                filename=name,
                sha256=sha256_file(str(arc)),
                size_bytes=len(raw),
                format="TWIGGYGCM2",
                key_id="prod-2026-q4",
                plaintext_bytes=len(plaintext),
                uploaded_at=uploaded_at.isoformat(),
                passphrase=passphrase,
            )
            (bucket_dir / f"{name}.manifest.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )

    t0 = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    # Deliberately invert filename order vs uploaded_at timestamp order!
    _create_backup("backup_z_oldest_by_ts.dump.gcm", t0)
    _create_backup("backup_m_second.dump.gcm", t0 + timedelta(hours=6))
    _create_backup("backup_b_third.dump.gcm", t0 + timedelta(hours=12))
    _create_backup("backup_a_newest_by_ts.dump.gcm", t0 + timedelta(hours=18))
    # Add two unverified/corrupt archives with lexicographically NEWEST names!
    _create_backup("backup_zzz_corrupt_gcm.dump.gcm", t0 + timedelta(hours=24), corrupt=True)
    _create_backup("backup_zzy_no_manifest.dump.gcm", t0 + timedelta(hours=25), write_manifest=False)

    deleted_objs: list[str] = []

    def _fake_run_cli(cmd: list[str]) -> str:
        # Mock aws s3 / gcloud storage commands against bucket_dir.
        if cmd[:3] == ["aws", "s3", "ls"]:
            lines = [f"2026-12-27 00:00:00 1000 {p.name}" for p in sorted(bucket_dir.iterdir())]
            return "\n".join(lines) + "\n"
        if cmd[:3] == ["gcloud", "storage", "ls"]:
            lines = [f"{base_uri}/{p.name}" for p in sorted(bucket_dir.iterdir())]
            return "\n".join(lines) + "\n"
        if cmd[:3] in (["aws", "s3", "cp"], ["gcloud", "storage", "cp"]):
            src, dst = cmd[3], cmd[4]
            fname = src.rsplit("/", 1)[-1]
            src_path = bucket_dir / fname
            if not src_path.is_file():
                raise offsite_mod.OffsiteBackupError(f"404 Not Found: {src}")
            shutil.copy2(src_path, dst)
            return ""
        if cmd[:3] in (["aws", "s3", "rm"], ["gcloud", "storage", "rm"]):
            target = cmd[3]
            fname = target.rsplit("/", 1)[-1]
            deleted_objs.append(fname)
            (bucket_dir / fname).unlink(missing_ok=True)
            return ""
        raise AssertionError(f"Unexpected CLI invocation: {cmd}")

    monkeypatch.setattr(offsite_mod, "_run_cli", _fake_run_cli)

    # Prune with keep_count=1 (must STILL keep >=3 verified backups!).
    res = prune_offsite_backups(base_uri, keep_count=1, passphrase=passphrase)
    assert res.kept_verified == 3
    # ONLY the oldest by verified manifest uploaded_at (`backup_z_oldest_by_ts.dump.gcm`) may be pruned!
    assert res.pruned_files == ["backup_z_oldest_by_ts.dump.gcm"]
    assert set(res.unverified_ignored or []) == {
        "backup_zzz_corrupt_gcm.dump.gcm",
        "backup_zzy_no_manifest.dump.gcm",
    }
    # The 3 newest verified archives (including `backup_a_newest_by_ts.dump.gcm`) MUST remain intact!
    remaining = {p.name for p in bucket_dir.glob("*.dump.gcm")}
    assert {
        "backup_a_newest_by_ts.dump.gcm",
        "backup_b_third.dump.gcm",
        "backup_m_second.dump.gcm",
    }.issubset(remaining)

    # Re-running prune with only 3 verified + 2 unverified MUST prune ZERO files!
    res2 = prune_offsite_backups(base_uri, keep_count=1, passphrase=passphrase)
    assert res2.kept_verified == 3
    assert res2.pruned_files == []


# ==============================================================================
# A-09: restore_drill.sh Strict Target-DB Allowlist & Injection Rejection
# ==============================================================================


@pytest.mark.parametrize(
    "bad_db",
    [
        "twiggy_genie",
        "twiggy_genie_eval",
        "twiggy_genie_test",
        "twiggy_genie_e2e",
        "postgres",
        "twiggy_restore_drill_x'; DROP TABLE users;--",
        "twiggy_restore_drill_$(id)",
        "twiggy_restore_drill_with space",
        "twiggy_restore_drill_UPPERCASE",
        "twiggy_restore_drill_bad-dash",
        "twiggy_restore_drill_",
    ],
)
def test_a09_restore_drill_rejects_malicious_and_malformed_target_db(
    bad_db: str,
) -> None:
    """restore_drill.sh rejects protected DBs, SQL fragments, shell metacharacters, spaces, and invalid names."""
    proc = subprocess.run(
        [
            str(SCRIPTS_DIR / "restore_drill.sh"),
            "--host",
            "127.0.0.1",
            "--port",
            "55432",
            "--user",
            "twiggy",
            "--target-db",
            bad_db,
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 3, f"Expected exit 3 for {bad_db!r}, got {proc.returncode}: {proc.stderr}"


# ==============================================================================
# A-10: Comprehensive Secret Redaction (AQ., AIza, sk-, Query Params, Headers)
# ==============================================================================


def test_a10_secret_redaction_scrubs_aq_gemini_keys_query_params_and_provider_errors() -> None:
    """Synthetic AQ., AIza, sk-, query-string, header, and URL credentials are scrubbed across logs, audit, and provider exceptions."""
    fake_aq = "AQ.SyntheticGeminiTestKeyAbCdEf0123456789xyz"
    fake_aiza = "AIzaSySyntheticTestKey0123456789abcdef"
    fake_sk = "sk-proj-SyntheticOpenAIKey0123456789"
    fake_url = "https://generativelanguage.googleapis.com/v1/models?key=SyntheticUrlKey1234567890"
    fake_hdr = "x-goog-api-key: SyntheticHeaderApiKey123456"

    sample = f"err {fake_aq} {fake_aiza} {fake_sk} {fake_url} {fake_hdr}"
    redacted = redact_log_text(sample)
    for secret in (
        fake_aq,
        fake_aiza,
        fake_sk,
        "SyntheticUrlKey1234567890",
        "SyntheticHeaderApiKey123456",
    ):
        assert secret not in redacted

    # Verify provider redact_secrets & LLMProviderError scrub AQ. even when not passed explicitly.
    prov_err = LLMProviderError(
        provider="gemini",
        code="LLM_PROVIDER_ERROR",
        message=f"Upstream rejected key {fake_aq} at {fake_url}",
    )
    assert fake_aq not in str(prov_err)
    assert "SyntheticUrlKey1234567890" not in str(prov_err)
    assert fake_aq not in redact_secrets(sample)

    # Verify JsonLogFormatter & MCP audit sanitizer both scrub AQ. keys.
    formatter = JsonLogFormatter()
    rec = logging.LogRecord(
        name="audit.test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=sample,
        args=(),
        exc_info=None,
    )
    formatted = formatter.format(rec)
    assert fake_aq not in formatted
    assert "SyntheticUrlKey1234567890" not in formatted

    scrubbed_args = sanitize_tool_args({"note": sample})
    assert fake_aq not in scrubbed_args["note"]
