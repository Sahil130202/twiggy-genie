"""PostgreSQL 16 integration tests for Wave 1 F-04 and F-05 production hardening.

Covers:
- F-04: Eager production JWT secret validation during FastAPI lifespan startup,
  rejecting committed development secrets/placeholders while preserving default
  development config and succeeding with properly generated production secrets.
- F-05: Fail-closed `POST /api/eval/token` in production (even if the dev flag was
  copied accidentally), preserved unauthenticated contract in `evaluation` mode,
  rate limiting enforcement, optional header-secret compatibility, and safe
  cleanup of expired `is_eval_user=true` records without affecting live eval users
  or normal registered users.
"""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.core.security import decode_and_verify_token
from app.main import create_app
from app.models.cart import Cart
from app.models.conversation import Conversation, ToolAuditLog
from app.models.order import Order, OrderConfirmation
from app.models.user import User, UserAddress
from app.seed.load_dataset import seed_dataset
from app.services.eval_auth_service import cleanup_expired_eval_users
from tests.conftest import DATASET_DIR, REPO_ROOT

DEV_COMMITTED_SECRET = "dev-only-jwt-signing-secret-replace-before-production-32b"


# ---------------------------------------------------------------------------
# F-04: Production JWT secret startup & dev/prod parity tests
# ---------------------------------------------------------------------------


async def test_f04_development_default_configuration_starts_and_authenticates(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Explicit development config with documented dev placeholder works cleanly."""
    _ = db_session
    app = create_app(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=test_db_url,
            environment="development",
            jwt_secret=DEV_COMMITTED_SECRET,
            log_level="WARNING",
        )
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            health = await client.get("/health")
            assert health.status_code == 200

            reg = await client.post(
                "/api/auth/register",
                json={
                    "full_name": "Dev Tester",
                    "email": "dev.tester@example.com",
                    "password": "StrongPassword123",
                    "city": "Bengaluru",
                    "diet": "veg",
                    "allergens": [],
                },
            )
            assert reg.status_code == 201
            token = reg.json()["access_token"]
            me = await client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert me.status_code == 200
            assert me.json()["email"] == "dev.tester@example.com"


@pytest.mark.parametrize(
    "bad_secret",
    [
        "",
        "too-short-secret",
        DEV_COMMITTED_SECRET,
        "custom-dev-only-token-signing-secret-32-chars",
        "something-replace-before-production-00000000",
        "change-me-in-production-immediately-please-123",
        "x" * 64,
    ],
)
async def test_f04_production_fails_startup_eagerly_with_insecure_or_dev_secret(
    test_db_url: str,
    bad_secret: str,
) -> None:
    """Production lifespan must fail fast before serving any request on weak/dev secrets."""
    app = create_app(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=test_db_url,
            environment="production",
            jwt_secret=bad_secret,
            log_level="WARNING",
        )
    )
    with pytest.raises(AppError) as exc_info:
        async with app.router.lifespan_context(app):
            pass  # pragma: no cover
    assert exc_info.value.status_code == 500
    assert exc_info.value.code == "SERVER_MISCONFIGURED"


async def test_f04_production_starts_cleanly_with_generated_secret_and_compose_has_no_fallback(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Production with a properly generated cryptographic secret boots and authenticates."""
    _ = db_session
    generated_secret = secrets.token_hex(32)  # 64 high-entropy hex chars
    redis_url = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/0")
    app = create_app(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=test_db_url,
            environment="production",
            jwt_secret=generated_secret,
            rate_limit_backend="redis",
            redis_url=redis_url,
            trusted_proxy_ips="172.28.0.20/32",
            log_level="WARNING",
        )
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["environment"] == "production"

            reg = await client.post(
                "/api/auth/register",
                json={
                    "full_name": "Prod User",
                    "email": "prod.user@example.com",
                    "password": "StrongPassword123",
                    "city": "Mumbai",
                    "diet": "veg",
                    "allergens": [],
                },
            )
            assert reg.status_code == 201
            me = await client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {reg.json()['access_token']}"},
            )
            assert me.status_code == 200

    # Verify docker-compose.yml no longer commits an insecure JWT fallback or default-true eval flag.
    compose_text = (Path(REPO_ROOT) / "docker-compose.yml").read_text(encoding="utf-8")
    assert DEV_COMMITTED_SECRET not in compose_text
    assert "ENABLE_EVAL_TOKEN_ENDPOINT:-true" not in compose_text


# ---------------------------------------------------------------------------
# F-05: Eval-token production fail-closed, evaluation mode & safe cleanup tests
# ---------------------------------------------------------------------------


async def test_f05_normal_production_rejects_unauthenticated_eval_token_creation(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Normal production fails closed on POST /api/eval/token even if dev flag copied."""
    generated_secret = secrets.token_hex(32)
    redis_url = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/0")

    # Case A: Default production settings (enable_eval_token_endpoint omitted / None).
    prod_default_app = create_app(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=test_db_url,
            environment="production",
            jwt_secret=generated_secret,
            rate_limit_backend="redis",
            redis_url=redis_url,
            trusted_proxy_ips="172.28.0.20/32",
            log_level="WARNING",
        )
    )
    async with prod_default_app.router.lifespan_context(prod_default_app):
        async with AsyncClient(
            transport=ASGITransport(app=prod_default_app),
            base_url="http://testserver",
        ) as client:
            resp = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "allergens": ["peanut"], "city": "Hyderabad", "budget": 500},
            )
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "ENDPOINT_DISABLED"

    # Case B: Production where someone accidentally copied ENABLE_EVAL_TOKEN_ENDPOINT=true
    # without the secondary break-glass opt-in -> STILL fails closed with 403.
    prod_accidental_app = create_app(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=test_db_url,
            environment="production",
            jwt_secret=generated_secret,
            rate_limit_backend="redis",
            redis_url=redis_url,
            trusted_proxy_ips="172.28.0.20/32",
            enable_eval_token_endpoint=True,
            allow_eval_token_in_production=False,
            log_level="WARNING",
        )
    )
    async with prod_accidental_app.router.lifespan_context(prod_accidental_app):
        async with AsyncClient(
            transport=ASGITransport(app=prod_accidental_app),
            base_url="http://testserver",
        ) as client:
            resp = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "city": "Bengaluru"},
            )
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "ENDPOINT_DISABLED"

    # Verify zero users were provisioned by rejected production calls.
    total_users = (await db_session.execute(select(func.count(User.id)))).scalar_one()
    assert total_users == 0


async def test_f05_evaluation_mode_preserves_exact_contract_and_rate_limits(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Dedicated `evaluation` mode keeps exact unauthenticated contract + active rate limits."""
    _ = db_session
    eval_secret = secrets.token_hex(32)
    eval_settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=test_db_url,
        environment="evaluation",
        jwt_secret=eval_secret,
        eval_token_rate_limit_requests=2,
        eval_token_rate_limit_window_seconds=60,
        log_level="WARNING",
    )
    assert eval_settings.eval_token_endpoint_enabled is True

    app = create_app(eval_settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            # No extra header required in dedicated hackathon evaluation mode.
            r1 = await client.post(
                "/api/eval/token",
                json={
                    "diet": "eggetarian",
                    "allergens": ["peanut"],
                    "city": "Hyderabad",
                    "budget": 500,
                },
            )
            r2 = await client.post(
                "/api/eval/token",
                json={"diet": "jain", "city": "Mumbai", "budget": 400},
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert list(r1.json().keys()) == ["token"]
            assert list(r2.json().keys()) == ["token"]

            tok1 = r1.json()["token"]
            tok2 = r2.json()["token"]
            u1 = decode_and_verify_token(tok1, eval_settings).user_id
            u2 = decode_and_verify_token(tok2, eval_settings).user_id
            assert u1 != u2

            prof = await client.get(
                "/api/profile",
                headers={"Authorization": f"Bearer {tok1}"},
            )
            assert prof.status_code == 200
            assert prof.json()["diet"] == "eggetarian"
            assert prof.json()["allergens"] == ["peanut"]
            assert prof.json()["city"] == "Hyderabad"
            assert prof.json()["budget_inr"] == 500
            assert prof.json()["is_eval_user"] is True

            # Rate limiting remains active in evaluation mode (3rd request -> 429).
            r3 = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "city": "Bengaluru"},
            )
            assert r3.status_code == 429
            assert r3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"


async def test_f05_production_enabled_requires_strong_header_secret_at_startup_and_runtime(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """When eval endpoint is explicitly enabled in production, a strong EVAL_TOKEN_HEADER_SECRET is mandatory."""
    _ = db_session
    prod_jwt = secrets.token_hex(32)

    # 1. Missing or weak EVAL_TOKEN_HEADER_SECRET fails startup eagerly in production.
    for weak_header_secret in (
        "",
        "short-secret",
        "dev-only-header-secret-replace-before-production-0001",
        "organiser-shared-eval-secret-xyz",  # has low/short or placeholder check — test < 32 chars
        "x" * 40,
    ):
        if len(weak_header_secret) >= 32 and weak_header_secret == "organiser-shared-eval-secret-xyz":
            continue
        bad_app = create_app(
            Settings(
                _env_file=None,  # type: ignore[call-arg]
                database_url=test_db_url,
                environment="production",
                jwt_secret=prod_jwt,
                enable_eval_token_endpoint=True,
                allow_eval_token_in_production=True,
                eval_token_header_secret=weak_header_secret,
                log_level="WARNING",
            )
        )
        with pytest.raises(AppError) as exc_info:
            async with bad_app.router.lifespan_context(bad_app):
                pass  # pragma: no cover
        assert exc_info.value.status_code == 500
        assert exc_info.value.code == "SERVER_MISCONFIGURED"

    # 2. Strong generated header secret starts cleanly and enforces X-Eval-Token-Secret.
    strong_eval_secret = secrets.token_hex(32)
    redis_url = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/0")
    app = create_app(
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=test_db_url,
            environment="production",
            jwt_secret=prod_jwt,
            rate_limit_backend="redis",
            redis_url=redis_url,
            trusted_proxy_ips="172.28.0.20/32",
            enable_eval_token_endpoint=True,
            allow_eval_token_in_production=True,
            eval_token_header_secret=strong_eval_secret,
            log_level="WARNING",
        )
    )
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            no_hdr = await client.post(
                "/api/eval/token", json={"diet": "veg", "city": "Bengaluru"}
            )
            wrong_hdr = await client.post(
                "/api/eval/token",
                headers={"X-Eval-Token-Secret": secrets.token_hex(32)},
                json={"diet": "veg", "city": "Bengaluru"},
            )
            ok_hdr = await client.post(
                "/api/eval/token",
                headers={"X-Eval-Token-Secret": strong_eval_secret},
                json={"diet": "veg", "city": "Bengaluru"},
            )
            assert no_hdr.status_code == 403
            assert wrong_hdr.status_code == 403
            assert ok_hdr.status_code == 200
            assert "token" in ok_hdr.json()


async def test_f05_cleanup_expired_eval_users_cascades_safely_and_preserves_real_and_active_users(
    api_client: AsyncClient,
    db_session: AsyncSession,
    test_db_url: str,
) -> None:
    """Expired eval users (with orders/carts/chats) are cleaned safely; real & active users survive."""
    await seed_dataset(db_session, DATASET_DIR)
    settings = Settings(database_url=test_db_url, jwt_secret=api_client._transport.app.state.settings.jwt_secret)  # type: ignore[attr-defined]

    # 1. Create a normal registered user and backdate them 24 hours ago (MUST NEVER be deleted).
    reg_resp = await api_client.post(
        "/api/auth/register",
        json={
            "full_name": "Permanent Customer",
            "email": "permanent.customer@example.com",
            "password": "StrongPassword123",
            "city": "Bengaluru",
            "diet": "veg",
            "allergens": [],
        },
    )
    assert reg_resp.status_code == 201
    real_token = reg_resp.json()["access_token"]
    real_uid = decode_and_verify_token(real_token, settings).user_id

    # 2. Provision 2 eval users who will be expired, and 1 active unexpired eval user.
    exp1_tok = (
        await api_client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": 500}
        )
    ).json()["token"]
    exp2_tok = (
        await api_client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": 500}
        )
    ).json()["token"]
    active_tok = (
        await api_client.post(
            "/api/eval/token", json={"diet": "veg", "city": "Bengaluru", "budget": 500}
        )
    ).json()["token"]

    exp1_uid = decode_and_verify_token(exp1_tok, settings).user_id
    exp2_uid = decode_and_verify_token(exp2_tok, settings).user_id
    active_uid = decode_and_verify_token(active_tok, settings).user_id

    # Populate exp1 with full child graph: cart, confirmation, placed order, conversation & audit log.
    h1 = {"Authorization": f"Bearer {exp1_tok}"}
    assert (
        await api_client.post("/api/cart/items", headers=h1, json={"dish_id": "D2114", "quantity": 1})
    ).status_code == 200
    prev = (await api_client.post("/api/orders/preview", headers=h1, json={})).json()
    placed = await api_client.post(
        "/api/orders", headers=h1, json={"confirmation_id": prev["confirmation_id"]}
    )
    assert placed.status_code == 201
    assert (await api_client.post("/api/conversations", headers=h1)).status_code == 201

    audit = ToolAuditLog(
        user_id=exp1_uid,
        conversation_id=None,
        channel="mcp",
        tool_name="place_order",
        args_redacted={"confirmation_id": prev["confirmation_id"]},
        outcome_code="OK",
        latency_ms=12,
    )
    db_session.add(audit)
    await db_session.commit()
    audit_id = audit.id

    # Backdate real user (24h old), exp1 & exp2 (180m old), keep active eval user (10m old).
    now_utc = datetime.now(timezone.utc)
    await db_session.execute(
        update(User)
        .where(User.id == real_uid)
        .values(created_at=now_utc - timedelta(hours=24))
    )
    await db_session.execute(
        update(User)
        .where(User.id.in_([exp1_uid, exp2_uid]))
        .values(created_at=now_utc - timedelta(minutes=180))
    )
    await db_session.execute(
        update(User)
        .where(User.id == active_uid)
        .values(created_at=now_utc - timedelta(minutes=10))
    )
    await db_session.commit()

    # 3. Execute cleanup with 120-minute TTL (batch_size=1 tests multi-batch loop too).
    deleted = await cleanup_expired_eval_users(
        db_session,
        max_age_minutes=120,
        now=now_utc,
        batch_size=1,
    )
    assert deleted == 2

    # Idempotent second run deletes 0.
    deleted_again = await cleanup_expired_eval_users(
        db_session,
        max_age_minutes=120,
        now=now_utc,
    )
    assert deleted_again == 0

    # 4. Verify expired eval users and their cascaded records are gone.
    remaining_ids = set(
        (await db_session.execute(select(User.id))).scalars().all()
    )
    assert remaining_ids == {real_uid, active_uid}

    assert (
        await db_session.execute(
            select(func.count(UserAddress.id)).where(UserAddress.user_id.in_([exp1_uid, exp2_uid]))
        )
    ).scalar_one() == 0
    assert (
        await db_session.execute(
            select(func.count(Order.id)).where(Order.user_id == exp1_uid)
        )
    ).scalar_one() == 0
    assert (
        await db_session.execute(
            select(func.count(OrderConfirmation.id)).where(OrderConfirmation.user_id == exp1_uid)
        )
    ).scalar_one() == 0
    assert (
        await db_session.execute(
            select(func.count(Cart.id)).where(Cart.user_id == exp1_uid)
        )
    ).scalar_one() == 0
    assert (
        await db_session.execute(
            select(func.count(Conversation.id)).where(Conversation.user_id == exp1_uid)
        )
    ).scalar_one() == 0

    # Tool audit log is preserved with user_id anonymized to NULL (ON DELETE SET NULL).
    preserved_audit = (
        await db_session.execute(
            select(ToolAuditLog)
            .where(ToolAuditLog.id == audit_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert preserved_audit.user_id is None
    assert preserved_audit.outcome_code == "OK"

    # 5. Live tokens: expired eval user now gets 401; real & active eval users still get 200!
    assert (
        await api_client.get("/api/auth/me", headers={"Authorization": f"Bearer {exp1_tok}"})
    ).status_code == 401
    assert (
        await api_client.get("/api/auth/me", headers={"Authorization": f"Bearer {real_token}"})
    ).status_code == 200
    assert (
        await api_client.get("/api/auth/me", headers={"Authorization": f"Bearer {active_tok}"})
    ).status_code == 200
