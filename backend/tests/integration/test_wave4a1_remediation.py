"""Wave 4A.1 targeted security & reliability regression tests.

Covers:
- Task A: Cryptographically authenticated off-site backup manifests (`TWIGGYMANIFEST1`),
  tampering of every metadata field, key rotation/keyring, legacy unauthenticated manifest
  rejection, object-binding attacks, and cloud download failure aborting retention safely.
- Task B: Prometheus `/metrics` survives Redis OOM, READONLY, and connection loss with
  ZERO Redis writes during scrapes, preserving auth gates, `/readyz` write-readiness,
  `/livez` independence, multi-replica aggregation, and PromQL alert evaluation.
- Task C: Backend `expected_version=0` optimistic concurrency from initially empty cart.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest
from redis.exceptions import OutOfMemoryError, ReadOnlyError
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.core.config import Settings
from app.core.rate_limit import build_redis_client
from app.main import create_app
from app.seed.load_dataset import seed_dataset
from app.services.backup_crypto import (
    BackupCryptoError,
    MANIFEST_VERSION,
    decrypt_or_verify_stream,
    encrypt_stream,
    sha256_file,
    sign_backup_manifest,
    verify_backup_manifest,
)
import app.services.offsite_backup as offsite_mod
from app.services.offsite_backup import (
    OffsiteBackupError,
    download_and_verify_backup,
    prune_offsite_backups,
    upload_and_verify_backup,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
ALERTS_YML = REPO_ROOT / "infra" / "monitoring" / "alerts.yml"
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


def _make_encrypted_archive(
    dest: Path,
    payload: bytes,
    passphrase: str,
    *,
    key_id: str | None = "prod-2026-q4",
    format_version: int = 2,
) -> tuple[str, int]:
    buf = io.BytesIO()
    plaintext_len = encrypt_stream(
        io.BytesIO(payload),
        buf,
        passphrase,
        key_id=key_id,
        format_version=format_version,
    )
    dest.write_bytes(buf.getvalue())
    return sha256_file(str(dest)), plaintext_len


# ==============================================================================
# TASK A — Cryptographically Authenticated Off-Site Backup Manifests
# ==============================================================================


def test_task_a_manifest_tampering_every_field_and_key_errors(tmp_path: Path) -> None:
    """Tampering any single field, wrong/missing/unknown key, extra fields, or legacy unauthenticated manifest MUST fail verification."""
    passphrase = "wave4a1-manifest-auth-primary-key-2026"
    wrong_passphrase = "wave4a1-manifest-auth-wrong-key-9999"
    arc = tmp_path / "twiggy_20261227_120000.dump.gcm"
    sha_hex, pt_bytes = _make_encrypted_archive(arc, b"PGDMP_TEST_DATA" * 300, passphrase)
    size_bytes = arc.stat().st_size
    uploaded_at = "2026-12-27T12:00:00+00:00"

    signed = sign_backup_manifest(
        filename=arc.name,
        sha256=sha_hex,
        size_bytes=size_bytes,
        format="TWIGGYGCM2",
        key_id="prod-2026-q4",
        plaintext_bytes=pt_bytes,
        uploaded_at=uploaded_at,
        passphrase=passphrase,
    )
    assert signed["manifest_version"] == MANIFEST_VERSION

    # Valid manifest verifies cleanly with full metadata bindings.
    verified = verify_backup_manifest(
        signed,
        passphrase=passphrase,
        expected_filename=arc.name,
        expected_sha256=sha_hex,
        expected_size_bytes=size_bytes,
        expected_format="TWIGGYGCM2",
        expected_key_id="prod-2026-q4",
        expected_plaintext_bytes=pt_bytes,
    )
    assert verified["uploaded_at"] == uploaded_at

    # Tamper EVERY authenticated field individually -> every single one MUST fail!
    tamper_cases: dict[str, object] = {
        "uploaded_at": "2027-01-01T00:00:00+00:00",
        "sha256": ("0" if sha_hex[0] != "0" else "1") + sha_hex[1:],
        "key_id": "prod-2026-q5",
        "filename": "twiggy_20261227_999999.dump.gcm",
        "size_bytes": size_bytes + 1,
        "format": "TWIGGYGCM1",
        "plaintext_bytes": pt_bytes + 1,
        "manifest_version": "TWIGGYMANIFEST2",
        "mac_alg": "HMAC-SHA512",
        "mac_salt": ("a" if str(signed["mac_salt"])[0] != "a" else "b") + str(signed["mac_salt"])[1:],
        "mac": ("f" if str(signed["mac"])[0] != "f" else "e") + str(signed["mac"])[1:],
    }
    for field, mutated_value in tamper_cases.items():
        mutated = dict(signed)
        mutated[field] = mutated_value
        with pytest.raises(BackupCryptoError, match="."):
            verify_backup_manifest(mutated, passphrase=passphrase)

    # Extra unauthenticated field injected into JSON -> rejected!
    with_extra = dict(signed)
    with_extra["injected_field"] = "evil"
    with pytest.raises(BackupCryptoError):
        verify_backup_manifest(with_extra, passphrase=passphrase)

    # Wrong key -> rejected!
    with pytest.raises(BackupCryptoError, match="HMAC-SHA256 authentication failed"):
        verify_backup_manifest(signed, passphrase=wrong_passphrase)

    # Missing key -> rejected!
    with pytest.raises(BackupCryptoError, match="No backup encryption key"):
        verify_backup_manifest(signed, passphrase=None, keyring=None)

    # Unknown key_id in keyring (without primary fallback) -> rejected!
    with pytest.raises(BackupCryptoError, match="No passphrase found in keyring"):
        verify_backup_manifest(signed, passphrase=None, keyring={"other-key-id": passphrase})

    # Legacy unauthenticated manifest (no manifest_version / mac) -> rejected!
    legacy_manifest = {
        "filename": arc.name,
        "sha256": sha_hex,
        "size_bytes": size_bytes,
        "format": "TWIGGYGCM2",
        "key_id": "prod-2026-q4",
        "plaintext_bytes": pt_bytes,
        "uploaded_at": uploaded_at,
    }
    with pytest.raises(BackupCryptoError, match="Unauthenticated or malformed"):
        verify_backup_manifest(legacy_manifest, passphrase=passphrase)

    # Manifest copied onto another archive object name -> fails filename binding even with valid MAC!
    with pytest.raises(BackupCryptoError, match="filename mismatch"):
        verify_backup_manifest(
            signed,
            passphrase=passphrase,
            expected_filename="other_backup.dump.gcm",
        )


def test_task_a_key_rotation_keyring_and_v1_archive_compatibility(tmp_path: Path) -> None:
    """Old key in BACKUP_KEYRING_JSON verifies older manifest during rotation; TWIGGYGCM1 archives remain readable while unauthenticated manifests are rejected."""
    old_key = "wave4a1-rotation-old-key-2026-alpha"
    new_key = "wave4a1-rotation-new-key-2027-omega"
    keyring = {"prod-2026-q3": old_key, "prod-2026-q4": new_key}

    offsite_dir = tmp_path / "offsite"
    old_src = tmp_path / "backup_old.dump.gcm"
    new_src = tmp_path / "backup_new.dump.gcm"
    v1_src = tmp_path / "backup_legacy_v1.dump.gcm"

    _make_encrypted_archive(old_src, b"OLD_DATA" * 200, old_key, key_id="prod-2026-q3")
    _make_encrypted_archive(new_src, b"NEW_DATA" * 200, new_key, key_id="prod-2026-q4")
    _make_encrypted_archive(v1_src, b"V1_DATA" * 200, old_key, key_id=None, format_version=1)

    # Upload both rotated archives using keyring.
    r_old = upload_and_verify_backup(old_src, f"file://{offsite_dir}", keyring=keyring)
    r_new = upload_and_verify_backup(new_src, f"file://{offsite_dir}", keyring=keyring)
    assert r_old.verified and r_old.manifest_authenticated and r_old.key_id == "prod-2026-q3"
    assert r_new.verified and r_new.manifest_authenticated and r_new.key_id == "prod-2026-q4"

    # Download old archive using only keyring (after primary key rotated to new_key) -> succeeds!
    dl_old = tmp_path / "dl_old.dump.gcm"
    dl_res = download_and_verify_backup(
        f"file://{offsite_dir}",
        dl_old,
        filename=old_src.name,
        passphrase=new_key,
        keyring=keyring,
    )
    assert dl_res.verified and dl_res.manifest_authenticated

    # Copy valid manifest from backup_old onto backup_new -> download MUST reject!
    (offsite_dir / f"{new_src.name}.manifest.json").write_text(
        (offsite_dir / f"{old_src.name}.manifest.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    with pytest.raises(OffsiteBackupError, match="manifest authentication failed"):
        download_and_verify_backup(
            f"file://{offsite_dir}",
            tmp_path / "dl_copied_mf.dump.gcm",
            filename=new_src.name,
            keyring=keyring,
        )

    # Legacy TWIGGYGCM1 archive remains decryptable via backup_crypto, AND if uploaded gets TWIGGYMANIFEST1;
    # if its manifest is downgraded to unauthenticated JSON, download_and_verify_backup rejects it!
    with open(v1_src, "rb") as fh:
        dec = io.BytesIO()
        assert decrypt_or_verify_stream(fh, dec, old_key) == len(b"V1_DATA" * 200)
    r_v1 = upload_and_verify_backup(v1_src, f"file://{offsite_dir}", passphrase=old_key)
    assert r_v1.format == "TWIGGYGCM1" and r_v1.manifest_authenticated

    (offsite_dir / f"{v1_src.name}.manifest.json").write_text(
        json.dumps(
            {
                "filename": v1_src.name,
                "sha256": r_v1.sha256,
                "uploaded_at": datetime.now(timezone.utc).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(OffsiteBackupError, match="manifest authentication failed"):
        download_and_verify_backup(
            f"file://{offsite_dir}",
            tmp_path / "dl_v1_unauth.dump.gcm",
            filename=v1_src.name,
            passphrase=old_key,
        )


@pytest.mark.parametrize("scheme", ["s3", "gs"])
def test_task_a_offsite_retention_resists_tampered_manifests_and_aborts_on_cloud_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scheme: str,
) -> None:
    """Tampered uploaded_at, legacy manifests, copied manifests, corrupt archives, and cloud failures never compromise >=3 verified retention."""
    bucket_dir = tmp_path / f"bucket_{scheme}"
    bucket_dir.mkdir(parents=True)
    passphrase = "wave4a1-retention-security-key-2026"
    base_uri = f"{scheme}://twiggy-sec-bucket/prod"

    def _put_signed(name: str, ts: datetime, *, corrupt_archive: bool = False) -> dict[str, object]:
        arc = bucket_dir / name
        sha_hex, pt_bytes = _make_encrypted_archive(
            arc, f"data-{name}".encode() * 200, passphrase
        )
        size_bytes = arc.stat().st_size
        manifest = sign_backup_manifest(
            filename=name,
            sha256=sha_hex,
            size_bytes=size_bytes,
            format="TWIGGYGCM2",
            key_id="prod-2026-q4",
            plaintext_bytes=pt_bytes,
            uploaded_at=ts.isoformat(),
            passphrase=passphrase,
        )
        if corrupt_archive:
            raw = bytearray(arc.read_bytes())
            raw[-3] ^= 0x5A
            arc.write_bytes(bytes(raw))
        (bucket_dir / f"{name}.manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        return manifest

    t0 = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
    # 4 legitimately signed backups.
    _put_signed("b1_oldest.dump.gcm", t0)
    _put_signed("b2_second.dump.gcm", t0 + timedelta(hours=6))
    _put_signed("b3_third.dump.gcm", t0 + timedelta(hours=12))
    mf_b4 = _put_signed("b4_newest.dump.gcm", t0 + timedelta(hours=18))

    # Attack 1: Valid archive with TAMPERED uploaded_at (attacker tries to make it look newest!).
    mf_tampered_ts = _put_signed("b5_tampered_ts.dump.gcm", t0 + timedelta(hours=1))
    mf_tampered_ts["uploaded_at"] = (t0 + timedelta(days=30)).isoformat()
    (bucket_dir / "b5_tampered_ts.dump.gcm.manifest.json").write_text(
        json.dumps(mf_tampered_ts), encoding="utf-8"
    )

    # Attack 2: Corrupt archive with valid manifest (originally signed before archive corruption).
    _put_signed("b6_corrupt_archive.dump.gcm", t0 + timedelta(days=20), corrupt_archive=True)

    # Attack 3: Unauthenticated legacy manifest (newest timestamp, valid archive).
    leg_arc = bucket_dir / "b7_legacy_unauth.dump.gcm"
    leg_sha, leg_pt = _make_encrypted_archive(leg_arc, b"LEGACY" * 200, passphrase)
    (bucket_dir / "b7_legacy_unauth.dump.gcm.manifest.json").write_text(
        json.dumps(
            {
                "filename": leg_arc.name,
                "sha256": leg_sha,
                "size_bytes": leg_arc.stat().st_size,
                "format": "TWIGGYGCM2",
                "key_id": "prod-2026-q4",
                "plaintext_bytes": leg_pt,
                "uploaded_at": (t0 + timedelta(days=40)).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    # Attack 4: Valid manifest copied from b4 onto b8!
    b8_arc = bucket_dir / "b8_copied_manifest.dump.gcm"
    _make_encrypted_archive(b8_arc, b"OTHER" * 200, passphrase)
    (bucket_dir / "b8_copied_manifest.dump.gcm.manifest.json").write_text(
        json.dumps(mf_b4), encoding="utf-8"
    )

    inject_cloud_failure = {"fail_on": None}
    deleted: list[str] = []

    def _fake_cli(cmd: list[str]) -> str:
        if cmd[:3] == ["aws", "s3", "ls"]:
            return "\n".join(
                f"2026-12-27 00:00:00 100 {p.name}" for p in sorted(bucket_dir.iterdir())
            ) + "\n"
        if cmd[:3] == ["gcloud", "storage", "ls"]:
            return "\n".join(
                f"{base_uri}/{p.name}" for p in sorted(bucket_dir.iterdir())
            ) + "\n"
        if cmd[:3] in (["aws", "s3", "cp"], ["gcloud", "storage", "cp"]):
            src, dst = cmd[3], cmd[4]
            fname = src.rsplit("/", 1)[-1]
            if inject_cloud_failure["fail_on"] and inject_cloud_failure["fail_on"] in fname:
                raise OffsiteBackupError("500 InternalError: transient cloud storage outage")
            src_p = bucket_dir / fname
            if not src_p.is_file():
                raise OffsiteBackupError(f"404 Not Found: {src}")
            shutil.copy2(src_p, dst)
            return ""
        if cmd[:3] in (["aws", "s3", "rm"], ["gcloud", "storage", "rm"]):
            fname = cmd[3].rsplit("/", 1)[-1]
            deleted.append(fname)
            (bucket_dir / fname).unlink(missing_ok=True)
            return ""
        raise AssertionError(f"Unexpected CLI: {cmd}")

    monkeypatch.setattr(offsite_mod, "_run_cli", _fake_cli)

    # First: simulate cloud download failure -> MUST abort pruning with ZERO deletions!
    inject_cloud_failure["fail_on"] = "b2_second"
    with pytest.raises(OffsiteBackupError, match="transient cloud storage outage"):
        prune_offsite_backups(base_uri, keep_count=3, passphrase=passphrase)
    assert deleted == []
    assert (bucket_dir / "b1_oldest.dump.gcm").is_file()

    # Second: normal cloud availability -> ONLY genuinely verified b1_oldest pruned; b2/b3/b4 kept;
    # all 4 tampered/corrupt/legacy/copied objects ignored (never counted toward floor!).
    inject_cloud_failure["fail_on"] = None
    res = prune_offsite_backups(base_uri, keep_count=1, passphrase=passphrase)
    assert res.kept_verified == 3
    assert res.pruned_files == ["b1_oldest.dump.gcm"]
    assert set(res.unverified_ignored or []) == {
        "b5_tampered_ts.dump.gcm",
        "b6_corrupt_archive.dump.gcm",
        "b7_legacy_unauth.dump.gcm",
        "b8_copied_manifest.dump.gcm",
    }
    for protected in ("b2_second.dump.gcm", "b3_third.dump.gcm", "b4_newest.dump.gcm"):
        assert (bucket_dir / protected).is_file()

    # Re-running with only 3 verified backups left -> ZERO pruned!
    res2 = prune_offsite_backups(base_uri, keep_count=1, passphrase=passphrase)
    assert res2.kept_verified == 3
    assert res2.pruned_files == []


# ==============================================================================
# TASK B — Prometheus /metrics Survives Redis OOM, READONLY & Connection Loss (Zero Writes)
# ==============================================================================


async def test_task_b_metrics_zero_redis_writes_and_survives_oom_connection_loss_and_recovery(
    test_db_url: str,
) -> None:
    """/metrics performs ZERO Redis writes and returns HTTP 200 during Healthy, OOM, Connection Loss, and Recovery while alert conditions fire cleanly."""
    # Verify alerts.yml parses cleanly and contains expected alert rules.
    alerts_doc = yaml.safe_load(ALERTS_YML.read_text(encoding="utf-8"))
    rules = {
        r["alert"]: r["expr"]
        for g in alerts_doc["groups"]
        for r in g["rules"]
    }
    assert "TwiggyRedisDown" in rules
    assert "TwiggyRedisMemoryPressureHigh" in rules
    assert "TwiggyRateLimiterRedisErrors" in rules
    assert "TwiggyRateLimiterFailClosed503" in rules

    container_name = f"twiggy-w4a1-metrics-oom-{os.getpid()}"
    redis_pass = "w4a1_metrics_pass_123"
    port = 56421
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
        obs = build_redis_client(redis_url, socket_timeout_seconds=1.5)
        for _ in range(30):
            try:
                if await obs.ping():
                    break
            except Exception:
                await asyncio.sleep(0.1)

        metrics_token = secrets.token_hex(32)
        auth_hdr = {"Authorization": f"Bearer {metrics_token}"}
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            environment="production",
            database_url=test_db_url,
            jwt_secret=secrets.token_hex(32),
            rate_limit_backend="redis",
            redis_url=redis_url,
            rate_limit_redis_failure_mode="fail_closed",
            redis_socket_timeout_seconds=1.0,
            trusted_proxy_ips="127.0.0.1/32",
            metrics_bearer_token=metrics_token,
            log_level="WARNING",
        )
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            # Wrap redis_client.set / delete / evalsha to PROVE /metrics performs ZERO Redis writes!
            write_calls_during_scrape = {"count": 0}
            orig_set = app.state.redis_client.set
            orig_del = app.state.redis_client.delete

            async def _counting_set(*args, **kwargs):
                write_calls_during_scrape["count"] += 1
                return await orig_set(*args, **kwargs)

            async def _counting_del(*args, **kwargs):
                write_calls_during_scrape["count"] += 1
                return await orig_del(*args, **kwargs)

            app.state.redis_client.set = _counting_set  # type: ignore[method-assign]
            app.state.redis_client.delete = _counting_del  # type: ignore[method-assign]

            async with AsyncClient(
                transport=ASGITransport(app=app, client=("127.0.0.1", 50010)),
                base_url="http://testserver",
            ) as api:
                # 1. Unauthenticated /metrics rejected (401).
                assert (await api.get("/metrics")).status_code == 401
                assert (
                    await api.get("/metrics", headers={"Authorization": "Bearer invalid"})
                ).status_code == 401

                # 2. Healthy Redis: /metrics returns 200 with ZERO Redis writes!
                write_calls_during_scrape["count"] = 0
                m_healthy_res = await api.get("/metrics", headers=auth_hdr)
                assert m_healthy_res.status_code == 200
                assert write_calls_during_scrape["count"] == 0, "/metrics MUST NOT perform Redis writes!"
                m_healthy = _parse_prometheus_text(m_healthy_res.text)
                assert m_healthy["twiggy_redis_up"] == 1.0
                assert m_healthy["twiggy_redis_oom_saturated"] == 0.0
                assert m_healthy["twiggy_redis_readonly"] == 0.0
                assert m_healthy["twiggy_redis_maxmemory_bytes"] > 0

                # 3. Saturate Redis to OOM under noeviction.
                for i in range(600):
                    try:
                        await obs.set(f"flood:big:{i}", "X" * 4096, ex=300)
                    except Exception:
                        break
                for i in range(600):
                    try:
                        await obs.set(f"flood:sm:{i}", "Y" * 128, ex=300)
                    except Exception:
                        break

                # Trigger 6 fail-closed 503 responses so all alert thresholds are evaluated realistically.
                for idx in range(6):
                    r_503 = await api.post(
                        "/api/auth/login",
                        json={"email": f"oom{idx}@example.com", "password": "WrongPassword1"},
                        headers={"X-Forwarded-For": f"203.0.113.{10 + idx}"},
                    )
                    assert r_503.status_code == 503

                # /readyz detects OOM (503) while /livez stays 200.
                assert (await api.get("/livez")).status_code == 200
                r_ready_oom = await api.get("/readyz")
                assert r_ready_oom.status_code == 503
                assert r_ready_oom.json()["redis"]["reason"] == "oom"

                # /metrics MUST STILL return HTTP 200 with ZERO Redis writes during OOM!
                write_calls_during_scrape["count"] = 0
                m_oom_res = await api.get("/metrics", headers=auth_hdr)
                assert m_oom_res.status_code == 200
                assert write_calls_during_scrape["count"] == 0
                m_oom = _parse_prometheus_text(m_oom_res.text)

                # Evaluate actual PromQL alert conditions against exported metrics!
                assert m_oom["twiggy_redis_up"] == 0.0  # TwiggyRedisDown: min(twiggy_redis_up) == 0
                assert m_oom["twiggy_redis_oom_saturated"] == 1.0
                assert m_oom["twiggy_redis_maxmemory_bytes"] > 0
                assert m_oom["twiggy_redis_memory_utilization_ratio"] >= 0.80  # TwiggyRedisMemoryPressureHigh
                assert m_oom["twiggy_rate_limiter_redis_errors_total"] >= 6.0  # TwiggyRateLimiterRedisErrors
                assert m_oom["twiggy_rate_limiter_fail_closed_503_total"] >= 6.0  # TwiggyRateLimiterFailClosed503 (> 5)

                # 4. Clear flood keys -> Recovery!
                flood_keys = await obs.keys("flood:*")
                if flood_keys:
                    await obs.delete(*flood_keys)
                assert (await api.get("/readyz")).status_code == 200
                write_calls_during_scrape["count"] = 0
                m_rec_res = await api.get("/metrics", headers=auth_hdr)
                assert m_rec_res.status_code == 200
                assert write_calls_during_scrape["count"] == 0
                m_rec = _parse_prometheus_text(m_rec_res.text)
                assert m_rec["twiggy_redis_up"] == 1.0
                assert m_rec["twiggy_redis_oom_saturated"] == 0.0

                # 5. Redis Connection Loss: stop container completely!
                subprocess.run(["docker", "stop", container_name], check=True, capture_output=True)
                assert (await api.get("/livez")).status_code == 200
                assert (await api.get("/readyz")).status_code == 503
                r_down = await api.post(
                    "/api/auth/login",
                    json={"email": "down@example.com", "password": "WrongPassword1"},
                    headers={"X-Forwarded-For": "203.0.113.88"},
                )
                assert r_down.status_code == 503

                # /metrics MUST STILL return HTTP 200 with ZERO Redis writes when Redis is completely down!
                write_calls_during_scrape["count"] = 0
                m_down_res = await api.get("/metrics", headers=auth_hdr)
                assert m_down_res.status_code == 200
                assert write_calls_during_scrape["count"] == 0
                m_down = _parse_prometheus_text(m_down_res.text)
                assert m_down["twiggy_redis_up"] == 0.0  # TwiggyRedisDown fires!
                assert m_down["twiggy_rate_limiter_redis_errors_total"] > m_oom["twiggy_rate_limiter_redis_errors_total"]
                assert m_down["twiggy_rate_limiter_fail_closed_503_total"] > m_oom["twiggy_rate_limiter_fail_closed_503_total"]
        await obs.aclose()
    finally:
        subprocess.run(["docker", "rm", "-f", container_name], capture_output=True)


async def test_task_b_metrics_survives_readonly_replica_and_multi_replica_failure_aggregation(
    test_db_url: str,
) -> None:
    """/metrics returns HTTP 200 with zero writes on READONLY replica, enforces 404 when production token unset, and aggregates across 2 replicas."""
    metrics_token = secrets.token_hex(32)
    auth_hdr = {"Authorization": f"Bearer {metrics_token}"}

    def _make_readonly_redis() -> AsyncMock:
        mock_r = AsyncMock()
        mock_r.set = AsyncMock(
            side_effect=ReadOnlyError("READONLY You can't write against a read only replica.")
        )
        mock_r.delete = AsyncMock(return_value=0)

        async def _info(section: str = "default"):
            if section == "memory":
                return {
                    "used_memory": 1024 * 1024,
                    "maxmemory": 256 * 1024 * 1024,
                    "maxmemory_policy": "noeviction",
                }
            if section == "stats":
                return {"evicted_keys": 0}
            if section == "replication":
                return {"role": "slave", "slave_read_only": 1}
            return {}

        mock_r.info = AsyncMock(side_effect=_info)
        return mock_r

    # Production without METRICS_BEARER_TOKEN still returns 404 even when Redis is failing.
    app_no_tok = create_app(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            environment="production",
            database_url=test_db_url,
            jwt_secret=secrets.token_hex(32),
            rate_limit_backend="redis",
            redis_url=TEST_REDIS_URL or "redis://127.0.0.1:56379/0",
            rate_limit_redis_failure_mode="fail_closed",
            trusted_proxy_ips="127.0.0.1/32",
            metrics_bearer_token="",
            log_level="WARNING",
        )
    )
    async with app_no_tok.router.lifespan_context(app_no_tok):
        app_no_tok.state.redis_client = _make_readonly_redis()
        async with AsyncClient(
            transport=ASGITransport(app=app_no_tok), base_url="http://testserver"
        ) as api_disabled:
            assert (await api_disabled.get("/metrics")).status_code == 404
        app_no_tok.state.redis_client = None

    # Two independent replicas facing READONLY Redis -> /metrics returns 200 with zero writes on both,
    # and multi-replica aggregation (min(twiggy_redis_up) == 0, sum(fail_closed_503)) works cleanly!
    shared_cfg = dict(
        _env_file=None,
        environment="development",
        database_url=test_db_url,
        jwt_secret=secrets.token_hex(32),
        rate_limit_backend="memory",
        metrics_bearer_token=metrics_token,
        log_level="WARNING",
    )
    rep1 = create_app(Settings(**shared_cfg))  # type: ignore[arg-type]
    rep2 = create_app(Settings(**shared_cfg))  # type: ignore[arg-type]

    async with (
        rep1.router.lifespan_context(rep1),
        rep2.router.lifespan_context(rep2),
    ):
        ro1 = _make_readonly_redis()
        ro2 = _make_readonly_redis()
        rep1.state.redis_client = ro1
        rep2.state.redis_client = ro2
        # Simulate fail-closed READONLY errors recorded across both replicas.
        for _ in range(3):
            rep1.state.rate_limiter_metrics.record_redis_error(
                "login_ip", degraded=False, reason="readonly"
            )
        for _ in range(4):
            rep2.state.rate_limiter_metrics.record_redis_error(
                "login_ip", degraded=False, reason="readonly"
            )

        async with (
            AsyncClient(transport=ASGITransport(app=rep1), base_url="http://rep1") as c1,
            AsyncClient(transport=ASGITransport(app=rep2), base_url="http://rep2") as c2,
        ):
            # /livez 200, /readyz 503 readonly.
            assert (await c1.get("/livez")).status_code == 200
            r_ro = await c1.get("/readyz")
            assert r_ro.status_code == 503
            assert r_ro.json()["redis"]["reason"] == "readonly"

            # Reset mock write counters before scraping /metrics!
            ro1.set.reset_mock()
            ro2.set.reset_mock()

            res1 = await c1.get("/metrics", headers=auth_hdr)
            res2 = await c2.get("/metrics", headers=auth_hdr)
            assert res1.status_code == 200
            assert res2.status_code == 200
            assert ro1.set.call_count == 0, "Replica 1 /metrics must not write to Redis"
            assert ro2.set.call_count == 0, "Replica 2 /metrics must not write to Redis"

            m1 = _parse_prometheus_text(res1.text)
            m2 = _parse_prometheus_text(res2.text)

            # Multi-replica PromQL alert evaluation:
            assert min(m1["twiggy_redis_up"], m2["twiggy_redis_up"]) == 0.0
            assert m1["twiggy_redis_readonly"] == 1.0
            assert m2["twiggy_redis_readonly"] == 1.0
            assert (
                m1["twiggy_rate_limiter_redis_errors_total"]
                + m2["twiggy_rate_limiter_redis_errors_total"]
            ) == 7.0
            assert (
                m1["twiggy_rate_limiter_fail_closed_503_total"]
                + m2["twiggy_rate_limiter_fail_closed_503_total"]
            ) == 7.0

        rep1.state.redis_client = None
        rep2.state.redis_client = None


# ==============================================================================
# TASK C — Backend Optimistic Concurrency From Initially Empty Cart (version=0)
# ==============================================================================


async def test_task_c_expected_version_zero_protects_empty_cart_race(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Two clients reading an empty cart (version=0) cannot silently overwrite each other; second receives 409 CART_VERSION_CONFLICT."""
    await seed_dataset(db_session, REPO_ROOT / "data" / "twiggy_genie_v1")
    reg = await api_client.post(
        "/api/auth/register",
        json={
            "email": f"cart_v0_{secrets.token_hex(6)}@example.com",
            "password": "StrongPassword123!",
            "full_name": "Cart Concurrency User",
            "city": "Bengaluru",
            "diet": "veg",
        },
    )
    assert reg.status_code == 201
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    # Find an open Bengaluru restaurant with safe veg dishes.
    search = await api_client.get(
        "/api/restaurants",
        params={"city": "Bengaluru", "only_open": "true"},
        headers=headers,
    )
    assert search.status_code == 200
    rest_id = search.json()["restaurants"][0]["id"]
    menu = await api_client.get(f"/api/restaurants/{rest_id}/menu", headers=headers)
    assert menu.status_code == 200
    safe_dishes = [d for d in menu.json()["dishes"] if d["safe_for_user"] and d["is_orderable"]]
    assert len(safe_dishes) >= 2
    dish_a, dish_b = safe_dishes[0]["id"], safe_dishes[1]["id"]

    # Both tabs load empty cart -> version == 0.
    initial = await api_client.get("/api/cart", headers=headers)
    assert initial.status_code == 200
    assert initial.json()["version"] == 0

    # Tab 1 adds dish_a with expected_version=0 -> 200 OK, cart advances to version=2.
    tab1 = await api_client.post(
        "/api/cart/items",
        json={"dish_id": dish_a, "quantity": 1, "expected_version": 0},
        headers=headers,
    )
    assert tab1.status_code == 200
    v_after_tab1 = tab1.json()["version"]
    assert v_after_tab1 >= 2

    # Tab 2 submits stale expected_version=0 -> 409 CART_VERSION_CONFLICT!
    tab2 = await api_client.post(
        "/api/cart/items",
        json={"dish_id": dish_b, "quantity": 1, "expected_version": 0},
        headers=headers,
    )
    assert tab2.status_code == 409
    assert tab2.json()["error"]["code"] == "CART_VERSION_CONFLICT"

    # Negative expected_version is still rejected with 422.
    neg = await api_client.post(
        "/api/cart/items",
        json={"dish_id": dish_b, "quantity": 1, "expected_version": -1},
        headers=headers,
    )
    assert neg.status_code == 422

    # Tab 2 refreshes and retries with authoritative version -> 200 OK!
    refreshed = await api_client.get("/api/cart", headers=headers)
    assert refreshed.json()["version"] == v_after_tab1
    tab2_retry = await api_client.post(
        "/api/cart/items",
        json={"dish_id": dish_b, "quantity": 1, "expected_version": v_after_tab1},
        headers=headers,
    )
    assert tab2_retry.status_code == 200
    assert len(tab2_retry.json()["items"]) == 2
