"""Wave 3C operational hardening verification suite (O-2, O-3, O-4, O-5, O-6, O-7, O-8)."""

import asyncio
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.core.rate_limit import (
    RedisSlidingWindowRateLimiter,
    build_redis_client,
    collect_redis_telemetry,
)
from app.main import create_app
from app.services.backup_crypto import (
    BackupCryptoError,
    MAGIC_V1,
    MAGIC_V2,
    decrypt_or_verify_stream,
    encrypt_stream,
    inspect_stream,
    rekey_stream,
)
from app.services.offsite_backup import (
    MIN_VERIFIED_BACKUPS_TO_KEEP,
    download_and_verify_backup,
    prune_local_backups,
    upload_and_verify_backup,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "infra" / "scripts"
EVAL_DB_URL = os.environ.get(
    "EVAL_DATABASE_URL",
    "postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_eval",
)


def _pg_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PGPASSWORD"] = "twiggy_dev_password"
    return env


# ==============================================================================
# O-5: TWIGGYGCM2 Authenticated key_id, TWIGGYGCM1 Compatibility, Inspect & Rekey
# ==============================================================================


def test_o5_twiggygcm2_key_id_auth_v1_compat_inspect_and_streaming_rekey(
    tmp_path: Path,
) -> None:
    """TWIGGYGCM2 authenticates key_id via AAD, reads legacy TWIGGYGCM1, and stream-rekeys without plaintext on disk."""
    plaintext = (b"PGDMP_SYNTHETIC_CUSTOM_DUMP_PAYLOAD_" * 5000) + b"TAIL_MARKER_OK"
    old_key = "wave3c-old-backup-passphrase-2026-alpha"
    new_key = "wave3c-new-backup-passphrase-2027-omega"

    # 1. Legacy TWIGGYGCM1 creation, inspect, verify & decrypt compatibility.
    v1_buf = io.BytesIO()
    n_v1 = encrypt_stream(
        io.BytesIO(plaintext), v1_buf, old_key, chunk_size=4096, format_version=1
    )
    assert n_v1 == len(plaintext)
    v1_bytes = v1_buf.getvalue()
    assert v1_bytes.startswith(MAGIC_V1)
    assert b"PGDMP" not in v1_bytes

    v1_meta = inspect_stream(io.BytesIO(v1_bytes))
    assert v1_meta.format == "TWIGGYGCM1"
    assert v1_meta.version == 1
    assert v1_meta.key_id is None

    v1_dec = io.BytesIO()
    assert decrypt_or_verify_stream(io.BytesIO(v1_bytes), v1_dec, old_key) == len(plaintext)
    assert v1_dec.getvalue() == plaintext

    # 2. TWIGGYGCM2 with authenticated key_id="prod-2026-q4".
    v2_buf = io.BytesIO()
    encrypt_stream(
        io.BytesIO(plaintext),
        v2_buf,
        old_key,
        chunk_size=4096,
        key_id="prod-2026-q4",
        format_version=2,
    )
    v2_bytes = v2_buf.getvalue()
    assert v2_bytes.startswith(MAGIC_V2)
    assert b"PGDMP" not in v2_bytes

    v2_meta = inspect_stream(io.BytesIO(v2_bytes))
    assert v2_meta.format == "TWIGGYGCM2"
    assert v2_meta.version == 2
    assert v2_meta.key_id == "prod-2026-q4"

    # Tampering a single byte inside key_id ("prod-2026-q4" -> "prod-2026-q5") MUST fail GCM AAD check!
    tampered_key_id = bytearray(v2_bytes)
    idx = tampered_key_id.index(b"prod-2026-q4")
    tampered_key_id[idx + len("prod-2026-q4") - 1] = ord("5")
    with pytest.raises(BackupCryptoError, match="authentication failed"):
        decrypt_or_verify_stream(io.BytesIO(bytes(tampered_key_id)), None, old_key)

    # 3. Streaming rekey TWIGGYGCM1 -> TWIGGYGCM2 AND TWIGGYGCM2 -> TWIGGYGCM2 (new key_id).
    rekeyed_from_v1 = io.BytesIO()
    summary_v1 = rekey_stream(
        io.BytesIO(v1_bytes),
        rekeyed_from_v1,
        old_passphrase=old_key,
        new_passphrase=new_key,
        new_key_id="prod-2027-q1",
    )
    assert summary_v1["source_format"] == "TWIGGYGCM1"
    assert summary_v1["target_format"] == "TWIGGYGCM2"
    assert summary_v1["target_key_id"] == "prod-2027-q1"
    assert summary_v1["plaintext_bytes"] == len(plaintext)

    # Old key MUST fail on rekeyed archive; new key & keyring MUST succeed byte-for-byte.
    with pytest.raises(BackupCryptoError):
        decrypt_or_verify_stream(io.BytesIO(rekeyed_from_v1.getvalue()), None, old_key)

    rekeyed_dec = io.BytesIO()
    keyring = {"prod-2026-q4": old_key, "prod-2027-q1": new_key}
    assert (
        decrypt_or_verify_stream(
            io.BytesIO(rekeyed_from_v1.getvalue()), rekeyed_dec, keyring=keyring
        )
        == len(plaintext)
    )
    assert rekeyed_dec.getvalue() == plaintext

    # 4. CLI inspect + rekey on disk (ensures atomic chmod 600 output & zero leftover temp/plaintext files).
    src_file = tmp_path / "source.dump.gcm"
    dst_file = tmp_path / "rotated.dump.gcm"
    src_file.write_bytes(v2_bytes)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "backend")
    env["BACKUP_KEYRING_JSON"] = json.dumps({"prod-2026-q4": old_key})
    env["BACKUP_NEW_ENCRYPTION_KEY"] = new_key

    inspect_proc = subprocess.run(
        [sys.executable, "-m", "app.services.backup_crypto", "inspect", "--input", str(src_file)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    inspected = json.loads(inspect_proc.stdout)
    assert inspected["format"] == "TWIGGYGCM2"
    assert inspected["key_id"] == "prod-2026-q4"

    rekey_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.services.backup_crypto",
            "rekey",
            "--input",
            str(src_file),
            "--output",
            str(dst_file),
            "--new-key-id",
            "prod-2027-q1",
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    rekey_out = json.loads(rekey_proc.stdout)
    assert rekey_out["target_key_id"] == "prod-2027-q1"
    assert (dst_file.stat().st_mode & 0o777) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["rotated.dump.gcm", "source.dump.gcm"]


# ==============================================================================
# O-2: Redis volatile-ttl Memory Saturation, Eviction, Recovery & /metrics
# ==============================================================================


async def test_o2_redis_volatile_ttl_saturation_eviction_recovery_and_metrics(
    test_db_url: str,
) -> None:
    """Live Redis 7 with maxmemory + volatile-ttl evicts expiring keys under saturation while rate limiter stays healthy and /metrics reports telemetry."""
    # Spin up an isolated tiny-memory Redis 7 container (2 MiB maxmemory, volatile-ttl).
    container_name = f"twiggy-o2-memtest-{os.getpid()}"
    redis_pass = "o2_memtest_pass_123"
    port = 56389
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
            "2mb",
            "--maxmemory-policy",
            "volatile-ttl",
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
        client = build_redis_client(redis_url, socket_timeout_seconds=2.0)
        # Wait briefly for container startup.
        for _ in range(25):
            try:
                if await client.ping():
                    break
            except Exception:
                await asyncio.sleep(0.1)

        # Saturate Redis 2 MiB maxmemory with shorter-TTL expiring keys (10..20s) so volatile-ttl
        # triggers real evictions of near-expired keys while keeping fresher 60s rate-limit buckets intact!
        payload_blob = "X" * 16_384
        pipe = client.pipeline(transaction=False)
        for i in range(180):
            pipe.set(f"twiggy:memfill:{i}", payload_blob, ex=10 + (i % 10))
        await pipe.execute()

        # Verify rate limiter CONTINUES working cleanly under volatile-ttl saturation (no OOM crash!)
        # and still enforces 429 on a fresh 60s window key while shorter-TTL keys are evicted first.
        limiter = RedisSlidingWindowRateLimiter(
            redis_client=client,
            namespace="o2_pressure",
            max_requests=5,
            window_seconds=60,
            failure_mode="fail_closed",
        )
        for _ in range(5):
            await limiter.check_or_raise_async("user-under-pressure")
        with pytest.raises(Exception) as exc_429:
            await limiter.check_or_raise_async("user-under-pressure")
        assert getattr(exc_429.value, "status_code", None) == 429

        telemetry = await collect_redis_telemetry(client, warn_ratio=0.50)
        assert telemetry is not None
        assert telemetry["maxmemory_policy"] == "volatile-ttl"
        assert int(telemetry["maxmemory_bytes"]) == 2 * 1024 * 1024
        assert int(telemetry["evicted_keys"]) > 0

        # Verify /readyz and /metrics (with METRICS_BEARER_TOKEN auth!) expose Redis telemetry & counters.
        settings = Settings(
            environment="development",
            database_url=test_db_url,
            jwt_secret="wave3c-o2-metrics-jwt-secret-key-at-least-32-chars",
            rate_limit_backend="redis",
            redis_url=redis_url,
            rate_limit_redis_failure_mode="fail_closed",
            metrics_bearer_token="super-secret-metrics-token",
        )
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://testserver",
            ) as api:
                ready = await api.get("/readyz")
                assert ready.status_code == 200
                r_info = ready.json()["redis"]
                assert r_info["status"] == "connected"
                assert r_info["maxmemory_policy"] == "volatile-ttl"
                assert r_info["evicted_keys"] > 0

                # /metrics rejects missing/wrong token with 401 and serves Prometheus format with valid token.
                assert (await api.get("/metrics")).status_code == 401
                assert (
                    await api.get("/metrics", headers={"Authorization": "Bearer wrong"})
                ).status_code == 401
                m_res = await api.get(
                    "/metrics",
                    headers={"Authorization": "Bearer super-secret-metrics-token"},
                )
                assert m_res.status_code == 200
                assert "twiggy_redis_up 1" in m_res.text
                assert "twiggy_redis_evicted_keys_total " in m_res.text
                assert "twiggy_redis_memory_utilization_ratio " in m_res.text
                assert "twiggy_rate_limiter_redis_errors_total 0" in m_res.text

        # Recovery check: flush memory-fill keys and confirm utilization drops cleanly.
        await client.flushdb()
        recovered = await collect_redis_telemetry(client, warn_ratio=0.80)
        assert recovered is not None
        assert float(recovered["memory_utilization_ratio"]) < float(
            telemetry["memory_utilization_ratio"]
        )
        await client.aclose()
    finally:
        subprocess.run(["docker", "stop", container_name], capture_output=True)


def test_o2_redis_tls_and_sentinel_client_construction() -> None:
    """build_redis_client supports TLS (rediss://) and Sentinel HA node parsing cleanly."""
    s = Settings(
        redis_sentinel_nodes="sentinel-1.internal:26379, sentinel-2.internal:26379, sentinel-3.internal",
        redis_sentinel_master_name="twiggy-master",
        rate_limit_backend="auto",
    )
    assert s.effective_rate_limit_backend == "redis"
    assert s.redis_sentinel_node_list == [
        ("sentinel-1.internal", 26379),
        ("sentinel-2.internal", 26379),
        ("sentinel-3.internal", 26379),
    ]

    tls_client = build_redis_client(
        "rediss://:pass@redis.example.com:6380/0",
        tls_cert_reqs="required",
    )
    assert tls_client.connection_pool.connection_kwargs.get("ssl_cert_reqs") == "required"

    sentinel_client = build_redis_client(
        "",
        sentinel_nodes=s.redis_sentinel_node_list,
        sentinel_master_name="twiggy-master",
        redis_password="pw",
    )
    assert sentinel_client is not None


# ==============================================================================
# O-3, O-4, O-7: Scheduled Backup, Off-Site Upload/Retention, Restore Drill
# ==============================================================================


async def test_o3_o4_o7_scheduled_backup_offsite_retention_and_restore_drill(
    tmp_path: Path,
    db_engine: AsyncEngine,
) -> None:
    """End-to-end live PostgreSQL 16 verification of overlap-locked backups, off-site upload/download, >=3 retention, upload-failure guard, and disposable restore drill."""
    backup_dir = tmp_path / "local_backups"
    offsite_dir = tmp_path / "offsite_bucket"
    lock_file = tmp_path / "backup.lock"
    backup_key = "wave3c-live-drill-backup-passphrase-2026"

    env = _pg_env()
    env["BACKUP_ENCRYPTION_KEY"] = backup_key
    env["BACKUP_KEY_ID"] = "drill-2026-q4"

    # 1. O-3: Overlap protection — holding exclusive flock causes scheduled_backup.sh to exit 4 with structured JSON.
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+") as held_lock:
        fcntl.flock(held_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        overlap_proc = subprocess.run(
            [
                str(SCRIPTS_DIR / "scheduled_backup.sh"),
                "--host",
                "127.0.0.1",
                "--port",
                "55432",
                "--user",
                "twiggy",
                "--database",
                "twiggy_genie_eval",
                "--backup-dir",
                str(backup_dir),
                "--lock-file",
                str(lock_file),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        fcntl.flock(held_lock.fileno(), fcntl.LOCK_UN)
    assert overlap_proc.returncode == 4
    overlap_json = json.loads(overlap_proc.stdout.strip())
    assert overlap_json["event"] == "scheduled_backup"
    assert overlap_json["status"] == "locked"

    # 2. O-3 + O-4: Run 4 real scheduled backups with off-site file:// upload & --local-keep 1 (must STILL keep >=3!).
    for idx in range(4):
        proc = subprocess.run(
            [
                str(SCRIPTS_DIR / "scheduled_backup.sh"),
                "--host",
                "127.0.0.1",
                "--port",
                "55432",
                "--user",
                "twiggy",
                "--database",
                "twiggy_genie_eval",
                "--backup-dir",
                str(backup_dir),
                "--lock-file",
                str(lock_file),
                "--key-id",
                "drill-2026-q4",
                "--offsite-uri",
                f"file://{offsite_dir}",
                "--local-keep",
                "1",  # Intentionally below floor of 3!
                "--offsite-keep",
                "2",  # Intentionally below floor of 3!
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        telemetry = json.loads(proc.stdout.strip().splitlines()[-1])
        assert telemetry["event"] == "scheduled_backup"
        assert telemetry["status"] == "ok"
        assert telemetry["offsite_uploaded"] is True
        assert telemetry["archive_metadata"]["format"] == "TWIGGYGCM2"
        assert telemetry["archive_metadata"]["key_id"] == "drill-2026-q4"
        assert backup_key not in proc.stdout
        assert "twiggy_dev_password" not in proc.stdout

    local_archives = sorted(backup_dir.glob("*.dump.gcm"))
    offsite_archives = sorted(offsite_dir.glob("*.dump.gcm"))
    assert len(local_archives) == MIN_VERIFIED_BACKUPS_TO_KEEP == 3
    assert len(offsite_archives) == MIN_VERIFIED_BACKUPS_TO_KEEP == 3

    # 3. O-4 failure guard: When off-site upload fails, scheduled_backup.sh exits non-zero AND does NOT prune local backups!
    fail_proc = subprocess.run(
        [
            str(SCRIPTS_DIR / "scheduled_backup.sh"),
            "--host",
            "127.0.0.1",
            "--port",
            "55432",
            "--user",
            "twiggy",
            "--database",
            "twiggy_genie_eval",
            "--backup-dir",
            str(backup_dir),
            "--lock-file",
            str(lock_file),
            "--offsite-uri",
            "unsupported://broken-bucket",
            "--local-keep",
            "3",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert fail_proc.returncode != 0
    fail_json = json.loads(fail_proc.stdout.strip().splitlines()[-1])
    assert fail_json["status"] == "failed"
    assert fail_json["local_retention"]["skipped_reason"] == "offsite_upload_failed"
    # All 3 prior backups + the newly created 4th local backup remain intact (zero pruned!).
    assert len(list(backup_dir.glob("*.dump.gcm"))) == 4

    # 4. O-7: Protected database guard blocks restore drill targeting twiggy_genie.
    guard_proc = subprocess.run(
        [
            str(SCRIPTS_DIR / "restore_drill.sh"),
            "--host",
            "127.0.0.1",
            "--port",
            "55432",
            "--user",
            "twiggy",
            "--backup-dir",
            str(backup_dir),
            "--target-db",
            "twiggy_genie",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert guard_proc.returncode == 3

    # 5. O-7 + O-4: Automated restore drill downloading latest archive from off-site mirror into disposable DB!
    drill_proc = subprocess.run(
        [
            str(SCRIPTS_DIR / "restore_drill.sh"),
            "--host",
            "127.0.0.1",
            "--port",
            "55432",
            "--user",
            "twiggy",
            "--offsite-uri",
            f"file://{offsite_dir}",
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    drill_report = json.loads(drill_proc.stdout.strip().splitlines()[-1])
    assert drill_report["event"] == "restore_drill"
    assert drill_report["status"] == "ok"
    assert drill_report["source"] == "offsite"
    assert drill_report["disposable_db_cleaned"] is True
    assert drill_report["archive_metadata"]["format"] == "TWIGGYGCM2"
    assert drill_report["archive_metadata"]["key_id"] == "drill-2026-q4"
    assert drill_report["verified"]["alembic_rev"] == "0005_wave3_db_constraints_and_indexes"
    assert drill_report["verified"]["pg_trgm"] is True
    assert drill_report["verified"]["table_count"] >= 15
    assert drill_report["verified"]["restaurants"] == 120
    assert drill_report["verified"]["dishes"] == 3000
    assert drill_report["verified"]["wave3b_constraints_triggers_indexes"] is True

    # Confirm the temporary disposable DB was actually dropped from PostgreSQL!
    async with db_engine.connect() as conn:
        remaining = (
            await conn.execute(
                text("SELECT count(*) FROM pg_database WHERE datname = :db"),
                {"db": drill_report["disposable_db"]},
            )
        ).scalar_one()
    assert remaining == 0


# ==============================================================================
# O-8: Scheduled Maintenance Overlap Protection & Structured Telemetry
# ==============================================================================


def test_o8_scheduled_maintenance_overlap_lock_and_telemetry(
    tmp_path: Path,
    test_db_url: str,
) -> None:
    """scheduled_maintenance.sh prevents overlapping runs, reports counts & duration, and leaks zero secrets."""
    lock_file = tmp_path / "maintenance.lock"
    env = os.environ.copy()
    env["DATABASE_URL"] = test_db_url

    # 1. Normal execution succeeds and outputs structured JSON telemetry without credentials.
    ok_proc = subprocess.run(
        [
            str(SCRIPTS_DIR / "scheduled_maintenance.sh"),
            "--lock-file",
            str(lock_file),
            "--eval-max-age-minutes",
            "120",
            "--batch-size",
            "500",
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    summary = json.loads(ok_proc.stdout.strip())
    assert summary["event"] == "maintenance_cleanup"
    assert summary["status"] == "ok"
    assert "duration_seconds" in summary
    assert "deleted_confirmations" in summary
    assert "deleted_revoked_tokens" in summary
    assert "deleted_eval_users" in summary
    assert "twiggy_dev_password" not in ok_proc.stdout

    # 2. Holding exclusive lock causes overlapping run to exit 4 cleanly.
    with open(lock_file, "a+") as held_lock:
        fcntl.flock(held_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked_proc = subprocess.run(
            [
                str(SCRIPTS_DIR / "scheduled_maintenance.sh"),
                "--lock-file",
                str(lock_file),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        fcntl.flock(held_lock.fileno(), fcntl.LOCK_UN)
    assert locked_proc.returncode == 4
    locked_json = json.loads(locked_proc.stdout.strip())
    assert locked_json["event"] == "maintenance_cleanup"
    assert locked_json["status"] == "locked"


# ==============================================================================
# O-2 & O-6: Static Production Config & Reverse Proxy Invariants
# ==============================================================================


def test_o2_o6_prod_compose_proxy_and_alert_invariants() -> None:
    """Verify production Compose volatile-ttl, alert rules, and Nginx/Caddy TLS/SSE/MCP/header invariants."""
    # Verify production Compose uses dedicated noeviction Redis + single-worker replicas + narrow TRUSTED_PROXY_IPS (A-02/A-03/A-05).
    prod_compose = (REPO_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "noeviction" in prod_compose
    assert "volatile-ttl" not in prod_compose
    assert "fail_closed" in prod_compose
    assert '--workers\n      - "1"' in prod_compose
    assert "TRUSTED_PROXY_IPS: ${TRUSTED_PROXY_IPS:-172.28.0.20/32}" in prod_compose
    assert "REDIS_SENTINEL_NODES" in prod_compose
    assert "REDIS_TLS_CA_CERT" in prod_compose

    alerts = (REPO_ROOT / "infra" / "monitoring" / "alerts.yml").read_text(encoding="utf-8")
    for alert_name in (
        "TwiggyRedisDown",
        "TwiggyRedisMemoryPressureHigh",
        "TwiggyRedisEvictionsActive",
        "TwiggyRateLimiterRedisErrors",
        "TwiggyRateLimiterFailClosed503",
    ):
        assert alert_name in alerts
    assert "sum(increase(twiggy_rate_limiter_redis_errors_total[5m]))" in alerts
    assert "sum(increase(twiggy_rate_limiter_fail_closed_503_total[5m]))" in alerts

    nginx_conf = (REPO_ROOT / "infra" / "proxy" / "nginx.conf").read_text(encoding="utf-8")
    assert "TLSv1.2 TLSv1.3" in nginx_conf
    assert "proxy_buffering off;" in nginx_conf
    assert "X-Accel-Buffering" in nginx_conf
    assert "location = /api/chat/stream" in nginx_conf
    assert "location = /mcp" in nginx_conf
    assert "client_max_body_size 128k;" in nginx_conf
    assert "deny all;" in nginx_conf
    # A-07: Security headers repeated inside both /api/chat/stream and /mcp location blocks (3 total occurrences incl. server block).
    assert nginx_conf.count('add_header Strict-Transport-Security "max-age=63072000; includeSubDomains" always;') >= 3
    assert nginx_conf.count('add_header X-Content-Type-Options "nosniff" always;') >= 3
    assert nginx_conf.count('add_header X-Frame-Options "DENY" always;') >= 3
    assert nginx_conf.count('add_header Referrer-Policy "strict-origin-when-cross-origin" always;') >= 3

    caddyfile = (REPO_ROOT / "infra" / "proxy" / "Caddyfile").read_text(encoding="utf-8")
    assert "protocols tls1.2 tls1.3" in caddyfile
    assert "flush_interval -1" in caddyfile
    assert "handle /api/chat/stream" in caddyfile
    assert "handle /mcp" in caddyfile
    assert "max_size 128KB" in caddyfile
    assert 'respond "Forbidden" 403' in caddyfile
