"""PostgreSQL integration tests for the mandatory POST /api/eval/token endpoint."""

from datetime import datetime, timedelta, timezone
import uuid

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import CITY_CENTROIDS
from app.core.security import decode_and_verify_token, mint_access_token
from app.main import create_app
from app.models.user import User, UserAddress
from tests.conftest import TEST_JWT_SECRET


async def test_eval_token_provisions_fresh_users_all_diets_allergens_and_centroid(
    api_client: AsyncClient,
    db_session: AsyncSession,
    test_db_url: str,
) -> None:
    settings = Settings(database_url=test_db_url, jwt_secret=TEST_JWT_SECRET)

    # All four supported user diets, including eggetarian, work unauthenticated.
    seen_user_ids: set[uuid.UUID] = set()
    for diet, city in [
        ("veg", "Hyderabad"),
        ("jain", "Mumbai"),
        ("eggetarian", "Bengaluru"),
        ("nonveg", "Chennai"),
    ]:
        resp = await api_client.post(
            "/api/eval/token",
            json={
                "diet": diet,
                "allergens": ["Peanut", "Fish", "sesame"],
                "city": city,
                "budget": 500,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert list(body.keys()) == ["token"]
        token = body["token"]

        claims = decode_and_verify_token(token, settings)
        assert claims.user_id not in seen_user_ids
        seen_user_ids.add(claims.user_id)

        # Token authenticates cleanly on protected /api/profile & /api/profile/addresses.
        prof_resp = await api_client.get(
            "/api/profile",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert prof_resp.status_code == 200
        prof = prof_resp.json()
        assert prof["id"] == str(claims.user_id)
        assert prof["diet"] == diet
        assert prof["city"] == city
        assert prof["budget_inr"] == 500
        assert prof["allergens"] == ["peanut"]
        assert prof["unsupported_allergens"] == ["fish", "sesame"]
        assert prof["is_eval_user"] is True
        assert prof["email"].startswith("eval+") and prof["email"].endswith("@eval.twiggy.local")

        # Verify default city-centroid delivery address matches documented coordinates.
        addr_resp = await api_client.get(
            "/api/profile/addresses",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert addr_resp.status_code == 200
        addrs = addr_resp.json()["addresses"]
        assert len(addrs) == 1
        expected_lat, expected_lng = CITY_CENTROIDS[city]
        assert addrs[0]["is_default"] is True
        assert addrs[0]["city"] == city
        assert addrs[0]["lat"] == expected_lat
        assert addrs[0]["lng"] == expected_lng

    # Identical payload still creates a distinct isolated user (never shared).
    dup1 = await api_client.post(
        "/api/eval/token",
        json={"diet": "veg", "city": "Pune"},
    )
    dup2 = await api_client.post(
        "/api/eval/token",
        json={"diet": "veg", "city": "Pune"},
    )
    assert dup1.status_code == 200
    assert dup2.status_code == 200
    u1 = decode_and_verify_token(dup1.json()["token"], settings).user_id
    u2 = decode_and_verify_token(dup2.json()["token"], settings).user_id
    assert u1 != u2

    # Eval user is non-loginable via password endpoint.
    db_u1 = (await db_session.execute(select(User).where(User.id == u1))).scalar_one()
    assert db_u1.password_hash.startswith("$argon2id$")
    login_attempt = await api_client.post(
        "/api/auth/login",
        json={"email": db_u1.email, "password": "AnyPassword123"},
    )
    assert login_attempt.status_code == 401

    # Verify DB row count matches 6 freshly created isolated users and 6 default addresses.
    all_eval_users = (
        await db_session.execute(select(User).where(User.is_eval_user.is_(True)))
    ).scalars().all()
    all_addrs = (await db_session.execute(select(UserAddress))).scalars().all()
    assert len(all_eval_users) == 6
    assert len(all_addrs) == 6


async def test_eval_token_rejects_user_id_unknown_fields_and_invalid_values(
    api_client: AsyncClient,
) -> None:
    # Caller-supplied user_id must return HTTP 422 (extra="forbid").
    with_uid = await api_client.post(
        "/api/eval/token",
        json={
            "user_id": str(uuid.uuid4()),
            "diet": "veg",
            "allergens": [],
            "city": "Hyderabad",
        },
    )
    assert with_uid.status_code == 422

    # Unknown property rejected with 422.
    extra_prop = await api_client.post(
        "/api/eval/token",
        json={"diet": "veg", "city": "Delhi", "is_admin": True},
    )
    assert extra_prop.status_code == 422

    # Invalid diet ('egg' is dish classification, not user diet).
    bad_diet = await api_client.post(
        "/api/eval/token",
        json={"diet": "egg", "city": "Delhi"},
    )
    assert bad_diet.status_code == 422

    # Unsupported city rejected.
    bad_city = await api_client.post(
        "/api/eval/token",
        json={"diet": "veg", "city": "Goa"},
    )
    assert bad_city.status_code == 422

    # Non-positive budget rejected.
    for bad_budget in (0, -250):
        resp = await api_client.post(
            "/api/eval/token",
            json={"diet": "veg", "city": "Delhi", "budget": bad_budget},
        )
        assert resp.status_code == 422


async def test_eval_token_rate_limit_disabled_flag_and_expiry(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    _ = db_session

    # 1. Feature flag disabled returns 403 ENDPOINT_DISABLED.
    disabled_app = create_app(
        Settings(
            database_url=test_db_url,
            jwt_secret=TEST_JWT_SECRET,
            environment="test",
            log_level="WARNING",
            enable_eval_token_endpoint=False,
        )
    )
    async with disabled_app.router.lifespan_context(disabled_app):
        async with AsyncClient(
            transport=ASGITransport(app=disabled_app),
            base_url="http://testserver",
        ) as client:
            resp = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "city": "Bengaluru"},
            )
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "ENDPOINT_DISABLED"

    # 2. Per-IP rate limit blocks after threshold and ignores spoofed X-Forwarded-For.
    limited_app = create_app(
        Settings(
            database_url=test_db_url,
            jwt_secret=TEST_JWT_SECRET,
            environment="test",
            log_level="WARNING",
            enable_eval_token_endpoint=True,
            eval_token_ttl_minutes=60,
            eval_token_rate_limit_requests=2,
            eval_token_rate_limit_window_seconds=60,
            trusted_proxy_ips="",
        )
    )
    async with limited_app.router.lifespan_context(limited_app):
        async with AsyncClient(
            transport=ASGITransport(app=limited_app),
            base_url="http://testserver",
        ) as client:
            r1 = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "city": "Delhi"},
                headers={"X-Forwarded-For": "1.1.1.1"},
            )
            r2 = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "city": "Delhi"},
                headers={"X-Forwarded-For": "2.2.2.2"},
            )
            # Even with a different spoofed X-Forwarded-For, untrusted peer IP is rate-limited.
            r3 = await client.post(
                "/api/eval/token",
                json={"diet": "veg", "city": "Delhi"},
                headers={"X-Forwarded-For": "3.3.3.3"},
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r3.status_code == 429
            assert r3.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"
            assert "retry-after" in {k.lower() for k in r3.headers}

            # 3. Verify token expiry enforcement on an eval user's JWT.
            settings = Settings(database_url=test_db_url, jwt_secret=TEST_JWT_SECRET)
            eval_uid = decode_and_verify_token(r1.json()["token"], settings).user_id
            expired, _ = mint_access_token(
                eval_uid,
                settings,
                ttl_minutes=1,
                now=datetime.now(timezone.utc) - timedelta(minutes=5),
            )
            exp_resp = await client.get(
                "/api/profile",
                headers={"Authorization": f"Bearer {expired}"},
            )
            assert exp_resp.status_code == 401
