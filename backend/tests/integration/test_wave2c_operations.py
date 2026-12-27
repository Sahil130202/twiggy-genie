"""PostgreSQL 16 tests for F-24 (operations, timeouts, probes, logs, cleanup, AES-GCM backup) and F-12 (server cap)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import io
import json
import logging
from pathlib import Path
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.db import build_async_engine
from app.core.logging import JsonLogFormatter, reset_request_id, set_request_id
from app.core.security import decode_and_verify_token
from app.main import create_app
from app.models.conversation import Conversation
from app.models.order import Order, OrderConfirmation
from app.models.user import RevokedToken, User
from app.seed.load_dataset import seed_dataset
from app.services.backup_crypto import (
    BackupCryptoError,
    decrypt_or_verify_stream,
    encrypt_stream,
)
from app.services.maintenance_service import run_maintenance_cleanup
from tests.conftest import DATASET_DIR, REPO_ROOT, TEST_JWT_SECRET


@asynccontextmanager
async def _running_app(settings: Settings) -> AsyncIterator[tuple[object, AsyncClient]]:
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
        ) as client:
            yield app, client
    finally:
        stop.set()
        await task


# ---------------------------------------------------------------------------
# F-24: PostgreSQL session timeouts & probes
# ---------------------------------------------------------------------------


async def test_f24_postgresql_session_timeouts_enforced(test_db_url: str) -> None:
    """build_async_engine configures real PostgreSQL statement/lock/idle-in-tx timeouts."""
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        db_statement_timeout_ms=150,
        db_lock_timeout_ms=250,
        db_idle_in_transaction_timeout_ms=2000,
    )
    engine = build_async_engine(settings)
    try:
        async with engine.connect() as conn:
            st = (await conn.execute(text("SHOW statement_timeout"))).scalar_one()
            lt = (await conn.execute(text("SHOW lock_timeout"))).scalar_one()
            it = (await conn.execute(text("SHOW idle_in_transaction_session_timeout"))).scalar_one()
            assert st == "150ms"
            assert lt == "250ms"
            assert it == "2s"

            # Verify PostgreSQL actively cancels a slow query exceeding statement_timeout!
            with pytest.raises(DBAPIError):
                await conn.execute(text("SELECT pg_sleep(0.5)"))
    finally:
        await engine.dispose()


async def test_f24_livez_independent_of_db_while_readyz_and_health_detect_outage(
    test_db_url: str,
) -> None:
    """/livez stays 200 even if DB unreachable; /readyz & /health return 503 on outage."""
    # Healthy DB -> /livez 200, /readyz 200, /health 200
    ok_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        log_level="WARNING",
    )
    async with _running_app(ok_settings) as (_app, client):
        assert (await client.get("/livez")).status_code == 200
        ready = await client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
        assert ready.json()["database"]["status"] == "connected"
        assert (await client.get("/health")).status_code == 200

    # Unreachable DB -> /livez MUST STILL return 200, while /readyz & /health return 503!
    bad_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url="postgresql+asyncpg://twiggy:bad@127.0.0.1:1/nonexistent",
        environment="test",
        jwt_secret=TEST_JWT_SECRET,
        db_connect_timeout_seconds=0.5,
        db_health_timeout_seconds=0.5,
        log_level="WARNING",
    )
    async with _running_app(bad_settings) as (_app, client):
        live = await client.get("/livez")
        assert live.status_code == 200
        assert live.json()["status"] == "alive"

        ready = await client.get("/readyz")
        assert ready.status_code == 503
        assert ready.json()["status"] == "not_ready"
        assert (await client.get("/health")).status_code == 503


async def test_f24_request_correlation_id_and_json_log_secret_redaction(
    api_client: AsyncClient,
) -> None:
    """X-Request-Id echoes across requests and JsonLogFormatter scrubs secrets & tracebacks."""
    resp_custom = await api_client.get("/livez", headers={"X-Request-Id": "req-corr-12345"})
    assert resp_custom.status_code == 200
    assert resp_custom.headers.get("x-request-id") == "req-corr-12345"

    # Malicious header value is ignored and replaced with a generated safe correlation ID.
    resp_bad = await api_client.get("/livez", headers={"X-Request-Id": "bad\nid/with spaces"})
    assert resp_bad.status_code == 200
    generated_id = resp_bad.headers.get("x-request-id") or ""
    assert len(generated_id) == 32 and generated_id.isalnum()

    # Verify JsonLogFormatter redacts JWTs, API keys, DB passwords, and exception tracebacks.
    formatter = JsonLogFormatter()
    tok = set_request_id("req-log-test-99")
    try:
        try:
            raise RuntimeError(
                "Failed with Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
                "and AIzaSySuperSecretKey123456789012345 "
                "on postgresql+asyncpg://twiggy:supersecretpw@postgres:5432/twiggy_genie"
            )
        except RuntimeError as err:
            record = logging.LogRecord(
                name="test.logger",
                level=logging.ERROR,
                pathname=__file__,
                lineno=1,
                msg="Auth failed for key sk-proj-abcdef1234567890",
                args=(),
                exc_info=(type(err), err, err.__traceback__),
            )
            record.authorization = "Bearer secret-header"
            record.password = "PlainPassword123"
            record.input_tokens = 42  # safe telemetry must NOT be redacted
            formatted = formatter.format(record)

        parsed = json.loads(formatted)
        assert parsed["request_id"] == "req-log-test-99"
        assert parsed["authorization"] == "[REDACTED]"
        assert parsed["password"] == "[REDACTED]"
        assert parsed["input_tokens"] == 42
        for forbidden in (
            "eyJhbGciOiJIUzI1NiJ9",
            "AIzaSySuperSecretKey",
            "supersecretpw",
            "sk-proj-abcdef1234567890",
            "PlainPassword123",
        ):
            assert forbidden not in formatted
    finally:
        reset_request_id(tok)


# ---------------------------------------------------------------------------
# F-24: Maintenance cleanup & AES-256-GCM authenticated backup crypto
# ---------------------------------------------------------------------------


async def test_f24_maintenance_cleanup_purges_expired_records_safely(
    api_client: AsyncClient,
    db_session: AsyncSession,
    test_db_url: str,
) -> None:
    """Cleanup purges expired confirmations, revoked tokens & eval users without touching active/order-linked rows."""
    await seed_dataset(db_session, DATASET_DIR)
    settings = Settings(database_url=test_db_url, jwt_secret=TEST_JWT_SECRET)
    now_utc = datetime.now(timezone.utc)

    # 1. Permanent regular user with:
    #    - 1 CONSUMED confirmation referenced by a placed Order (MUST BE PRESERVED)
    #    - 1 active unexpired PENDING confirmation (MUST BE PRESERVED)
    #    - 1 expired PENDING confirmation & 1 INVALIDATED confirmation (MUST BE DELETED)
    #    - 1 expired RevokedToken (MUST BE DELETED) and 1 active RevokedToken (MUST BE PRESERVED)
    reg = await api_client.post(
        "/api/auth/register",
        json={
            "full_name": "Retention User",
            "email": "retention.user@example.com",
            "password": "StrongPassword123",
            "city": "Bengaluru",
            "diet": "veg",
        },
    )
    assert reg.status_code == 201
    user_tok = reg.json()["access_token"]
    user_id = decode_and_verify_token(user_tok, settings).user_id
    hdr = {"Authorization": f"Bearer {user_tok}"}

    # Place 1 order -> creates a CONSUMED confirmation referenced by orders.confirmation_id.
    assert (
        await api_client.post("/api/cart/items", headers=hdr, json={"dish_id": "D2114", "quantity": 1})
    ).status_code == 200
    prev_consumed = (await api_client.post("/api/orders/preview", headers=hdr, json={})).json()
    consumed_cid = uuid.UUID(prev_consumed["confirmation_id"])
    assert (
        await api_client.post("/api/orders", headers=hdr, json={"confirmation_id": str(consumed_cid)})
    ).status_code == 201

    # Create invalidated confirmation, expired confirmation, and active unexpired confirmation.
    assert (
        await api_client.post("/api/cart/items", headers=hdr, json={"dish_id": "D2114", "quantity": 1})
    ).status_code == 200
    prev_inv = (await api_client.post("/api/orders/preview", headers=hdr, json={})).json()
    inv_cid = uuid.UUID(prev_inv["confirmation_id"])
    assert (
        await api_client.patch("/api/cart/items/D2114", headers=hdr, json={"quantity": 2})
    ).status_code == 200  # invalidates inv_cid

    prev_exp = (await api_client.post("/api/orders/preview", headers=hdr, json={})).json()
    exp_cid = uuid.UUID(prev_exp["confirmation_id"])
    await db_session.execute(
        update(OrderConfirmation)
        .where(OrderConfirmation.id == exp_cid)
        .values(expires_at=now_utc - timedelta(minutes=10))
    )

    prev_active = (await api_client.post("/api/orders/preview", headers=hdr, json={})).json()
    active_cid = uuid.UUID(prev_active["confirmation_id"])

    # Revoked tokens: 1 expired, 1 still valid.
    db_session.add(
        RevokedToken(
            jti="expired-jti-001",
            user_id=user_id,
            expires_at=now_utc - timedelta(minutes=5),
        )
    )
    db_session.add(
        RevokedToken(
            jti="active-jti-002",
            user_id=user_id,
            expires_at=now_utc + timedelta(minutes=30),
        )
    )

    # 1 expired eval user + 1 active eval user.
    e_exp_tok = (
        await api_client.post("/api/eval/token", json={"diet": "veg", "city": "Bengaluru"})
    ).json()["token"]
    e_act_tok = (
        await api_client.post("/api/eval/token", json={"diet": "veg", "city": "Bengaluru"})
    ).json()["token"]
    e_exp_uid = decode_and_verify_token(e_exp_tok, settings).user_id
    await db_session.execute(
        update(User)
        .where(User.id == e_exp_uid)
        .values(created_at=now_utc - timedelta(minutes=180))
    )
    await db_session.commit()

    summary = await run_maintenance_cleanup(
        db_session,
        eval_max_age_minutes=120,
        now=now_utc,
        batch_size=2,
    )
    assert summary.deleted_eval_users == 1
    assert summary.deleted_confirmations == 2  # inv_cid + exp_cid
    assert summary.deleted_revoked_tokens == 1  # expired-jti-001

    # Verify surviving records: consumed_cid + active_cid + active-jti-002 + Order intact.
    surviving_cids = set(
        (await db_session.execute(select(OrderConfirmation.id))).scalars().all()
    )
    assert surviving_cids == {consumed_cid, active_cid}
    assert (await db_session.execute(select(func.count(Order.id)))).scalar_one() == 1
    surviving_jtis = set(
        (await db_session.execute(select(RevokedToken.jti))).scalars().all()
    )
    assert surviving_jtis == {"active-jti-002"}

    # Idempotent second run deletes 0 across all categories.
    again = await run_maintenance_cleanup(db_session, eval_max_age_minutes=120, now=now_utc)
    assert again.deleted_eval_users == 0
    assert again.deleted_confirmations == 0
    assert again.deleted_revoked_tokens == 0


def test_f24_backup_crypto_aes256_gcm_roundtrip_and_tamper_detection() -> None:
    """AES-256-GCM streaming backup authenticates multi-chunk data and rejects any tampering."""
    passphrase = "strong-backup-passphrase-for-aes-256-gcm-test"
    plaintext = b"PGDMP-TEST-PAYLOAD-" + (b"0123456789abcdef" * 5000)

    encrypted_buf = io.BytesIO()
    written = encrypt_stream(
        io.BytesIO(plaintext),
        encrypted_buf,
        passphrase,
        chunk_size=4096,
    )
    assert written == len(plaintext)
    ciphertext = encrypted_buf.getvalue()
    assert b"PGDMP-TEST-PAYLOAD-" not in ciphertext

    # 1. Verify + decrypt with valid passphrase succeeds identically.
    assert decrypt_or_verify_stream(io.BytesIO(ciphertext), None, passphrase) == len(plaintext)
    out_buf = io.BytesIO()
    decrypt_or_verify_stream(io.BytesIO(ciphertext), out_buf, passphrase)
    assert out_buf.getvalue() == plaintext

    # 2. Wrong passphrase fails GCM tag verification.
    with pytest.raises(BackupCryptoError):
        decrypt_or_verify_stream(io.BytesIO(ciphertext), None, "wrong-backup-passphrase-0000")

    # 3. Single-bit flip in ciphertext fails authentication.
    tampered = bytearray(ciphertext)
    tampered[60] ^= 0x01
    with pytest.raises(BackupCryptoError):
        decrypt_or_verify_stream(io.BytesIO(bytes(tampered)), None, passphrase)

    # 4. Truncation fails authentication.
    with pytest.raises(BackupCryptoError):
        decrypt_or_verify_stream(io.BytesIO(ciphertext[:-20]), None, passphrase)

    # 5. Trailing garbage fails authentication.
    with pytest.raises(BackupCryptoError):
        decrypt_or_verify_stream(io.BytesIO(ciphertext + b"extra"), None, passphrase)


def test_f24_prod_compose_and_dockerfile_hardening_invariants() -> None:
    """Verify docker-compose.prod.yml and backend/Dockerfile satisfy production hardening checks."""
    prod_compose = (Path(REPO_ROOT) / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "RATE_LIMIT_BACKEND: redis" in prod_compose
    assert "fail_closed" in prod_compose
    assert "gemini-3.5-flash-lite" in prod_compose
    assert 'ENABLE_EVAL_TOKEN_ENDPOINT: "false"' in prod_compose
    assert "internal: true" in prod_compose
    assert "mem_limit:" in prod_compose
    assert "cpus:" in prod_compose
    assert "--timeout-graceful-shutdown" in prod_compose
    assert "5432:5432" not in prod_compose
    assert "6379:6379" not in prod_compose

    dockerfile = (Path(REPO_ROOT) / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "USER appuser" in dockerfile
    assert "--timeout-graceful-shutdown" in dockerfile


# ---------------------------------------------------------------------------
# F-12: Server-authoritative spending cap & confirmation invalidation via BFF/cart API
# ---------------------------------------------------------------------------


async def test_f12_cart_api_enforces_server_authoritative_cap_and_invalidates_confirmations(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Browser cannot override server active_max_total_inr or bypass confirmation invalidation."""
    await seed_dataset(db_session, DATASET_DIR)

    tok_a = (
        await api_client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": 500}
        )
    ).json()["token"]
    tok_b = (
        await api_client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": 500}
        )
    ).json()["token"]
    hdr_a = {"Authorization": f"Bearer {tok_a}"}
    hdr_b = {"Authorization": f"Bearer {tok_b}"}

    # Create a conversation for User A with persisted server-authoritative cap ₹300.
    conv_a = (await api_client.post("/api/conversations", headers=hdr_a)).json()["id"]
    conv_b = (await api_client.post("/api/conversations", headers=hdr_b)).json()["id"]
    await db_session.execute(
        update(Conversation)
        .where(Conversation.id == uuid.UUID(conv_a))
        .values(active_max_total_inr=300)
    )
    await db_session.commit()

    # 1. Cross-user conversation_id rejected with 404.
    r_cross = await api_client.post(
        "/api/cart/items",
        headers=hdr_a,
        json={"dish_id": "D2114", "quantity": 1, "conversation_id": conv_b},
    )
    assert r_cross.status_code == 404

    # 2. Adding 1 x D2114 (₹272 <= ₹300) succeeds without browser passing max_total_inr.
    r_ok1 = await api_client.post(
        "/api/cart/items",
        headers=hdr_a,
        json={"dish_id": "D2114", "quantity": 1, "conversation_id": conv_a},
    )
    assert r_ok1.status_code == 200
    assert r_ok1.json()["grand_total_inr"] == 272

    # 3. Preview order -> creates PENDING confirmation.
    prev = (await api_client.post("/api/orders/preview", headers=hdr_a, json={})).json()
    conf_id = prev["confirmation_id"]

    # 4. Tampered browser tries to RAISE cap with max_total_inr=99999 -> BLOCKED by server ₹300 cap!
    r_tamper = await api_client.post(
        "/api/cart/items",
        headers=hdr_a,
        json={
            "dish_id": "D2114",
            "quantity": 1,
            "max_total_inr": 99999,
            "conversation_id": conv_a,
        },
    )
    assert r_tamper.status_code == 422
    assert r_tamper.json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"

    # 5. Standalone REST request WITHOUT conversation_id uses permanent profile / explicit request params only (F-11 follow-up: never infers latest conversation).
    r_standalone = await api_client.post(
        "/api/cart/items",
        headers=hdr_a,
        json={"dish_id": "D2114", "quantity": 1, "max_total_inr": 500},
    )
    assert r_standalone.status_code == 422
    assert r_standalone.json()["error"]["code"] == "REQUEST_BUDGET_EXCEEDED"

    # 6. Legitimate cart mutation within cap invalidates pending confirmation (cannot bypass ConfirmationGate/preview).
    await db_session.execute(
        update(Conversation)
        .where(Conversation.id == uuid.UUID(conv_a))
        .values(active_max_total_inr=600)
    )
    await db_session.commit()
    r_ok2 = await api_client.post(
        "/api/cart/items",
        headers=hdr_a,
        json={"dish_id": "D2114", "quantity": 1, "conversation_id": conv_a},
    )
    assert r_ok2.status_code == 200
    assert (
        await api_client.post("/api/orders", headers=hdr_a, json={"confirmation_id": conf_id})
    ).status_code == 409

    # 7. Active conversation unsupported allergen (`fish`) blocks Fish Fry via direct cart API too.
    tok_fish = (
        await api_client.post("/api/eval/token", json={"diet": "nonveg", "city": "Delhi"})
    ).json()["token"]
    hdr_fish = {"Authorization": f"Bearer {tok_fish}"}
    conv_fish = (await api_client.post("/api/conversations", headers=hdr_fish)).json()["id"]
    await db_session.execute(
        update(Conversation)
        .where(Conversation.id == uuid.UUID(conv_fish))
        .values(active_unsupported_allergens=["fish"])
    )
    await db_session.commit()
    r_fish = await api_client.post(
        "/api/cart/items",
        headers=hdr_fish,
        json={"dish_id": "D0352", "quantity": 1, "conversation_id": conv_fish},
    )
    assert r_fish.status_code == 422
    assert r_fish.json()["error"]["code"] == "ALLERGEN_UNVERIFIABLE"
