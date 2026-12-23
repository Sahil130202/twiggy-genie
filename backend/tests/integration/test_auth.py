"""PostgreSQL integration tests for /api/auth/register, /api/auth/login, and /api/auth/me."""

from datetime import datetime, timedelta, timezone
import uuid

from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import CITY_CENTROIDS
from app.core.security import mint_access_token
from app.models.user import User, UserAddress
from tests.conftest import TEST_JWT_SECRET


async def test_register_login_and_me_flow(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    reg_payload = {
        "email": "  Alice.Tester@Example.COM  ",
        "password": "StrongPass123",
        "full_name": "Alice Tester",
        "diet": "eggetarian",
        "allergens": ["Peanut", "Fish"],
        "city": "Bengaluru",
        "budget_inr": 600,
        "max_spice_level": 3,
    }
    reg_resp = await api_client.post("/api/auth/register", json=reg_payload)
    assert reg_resp.status_code == 201
    reg_data = reg_resp.json()

    assert reg_data["token_type"] == "bearer"
    assert reg_data["access_token"]
    assert "password" not in reg_resp.text
    assert "password_hash" not in reg_resp.text
    assert "$argon2id$" not in reg_resp.text

    user_json = reg_data["user"]
    assert user_json["email"] == "alice.tester@example.com"
    assert user_json["diet"] == "eggetarian"
    assert user_json["allergens"] == ["peanut"]
    assert user_json["unsupported_allergens"] == ["fish"]
    assert user_json["city"] == "Bengaluru"
    assert user_json["budget_inr"] == 600
    assert user_json["max_spice_level"] == 3
    assert user_json["is_eval_user"] is False

    # Verify DB stored Argon2id hash (never plaintext) and created default city-centroid address.
    db_user = (
        await db_session.execute(
            select(User).where(User.email == "alice.tester@example.com")
        )
    ).scalar_one()
    assert db_user.password_hash.startswith("$argon2id$")
    assert db_user.password_hash != "StrongPass123"

    db_addr = (
        await db_session.execute(
            select(UserAddress).where(UserAddress.user_id == db_user.id)
        )
    ).scalar_one()
    expected_lat, expected_lng = CITY_CENTROIDS["Bengaluru"]
    assert db_addr.is_default is True
    assert db_addr.city == "Bengaluru"
    assert db_addr.lat == expected_lat
    assert db_addr.lng == expected_lng

    # Login succeeds with case-variant email and returns fresh JWT.
    login_resp = await api_client.post(
        "/api/auth/login",
        json={"email": "ALICE.TESTER@example.com", "password": "StrongPass123"},
    )
    assert login_resp.status_code == 200
    login_data = login_resp.json()
    assert login_data["user"]["id"] == user_json["id"]
    assert "password_hash" not in login_resp.text

    # /api/auth/me returns the authenticated user only.
    me_resp = await api_client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {login_data['access_token']}"},
    )
    assert me_resp.status_code == 200
    assert me_resp.json()["id"] == user_json["id"]
    assert "password_hash" not in me_resp.text


async def test_duplicate_email_returns_409_and_validation_rejects_bad_inputs(
    api_client: AsyncClient,
) -> None:
    payload = {
        "email": "dup@example.com",
        "password": "StrongPass123",
        "full_name": "First User",
        "diet": "veg",
        "city": "Delhi",
    }
    first = await api_client.post("/api/auth/register", json=payload)
    assert first.status_code == 201

    # Case-insensitive duplicate email must return 409 Conflict.
    second = await api_client.post(
        "/api/auth/register",
        json={**payload, "email": "DUP@EXAMPLE.COM", "full_name": "Second User"},
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "EMAIL_ALREADY_REGISTERED"

    # Invalid diet ('egg' is dish.veg_type, not user.diet) rejected with 422.
    bad_diet = await api_client.post(
        "/api/auth/register",
        json={**payload, "email": "baddiet@example.com", "diet": "egg"},
    )
    assert bad_diet.status_code == 422

    # Weak password rejected with 422 and raw password is NOT echoed in error response.
    weak_pw = await api_client.post(
        "/api/auth/register",
        json={**payload, "email": "weak@example.com", "password": "secretweakonly"},
    )
    assert weak_pw.status_code == 422
    assert "secretweakonly" not in weak_pw.text


async def test_login_failures_and_bearer_token_rejection_including_deleted_user(
    api_client: AsyncClient,
    db_session: AsyncSession,
    test_db_url: str,
) -> None:
    reg = await api_client.post(
        "/api/auth/register",
        json={
            "email": "bob@example.com",
            "password": "StrongPass123",
            "full_name": "Bob",
            "diet": "nonveg",
            "city": "Mumbai",
        },
    )
    assert reg.status_code == 201
    token = reg.json()["access_token"]
    user_id = uuid.UUID(reg.json()["user"]["id"])

    # Wrong password & unknown email both return uniform 401.
    bad_pw = await api_client.post(
        "/api/auth/login",
        json={"email": "bob@example.com", "password": "WrongPassword1"},
    )
    assert bad_pw.status_code == 401
    assert bad_pw.json()["error"]["code"] == "INVALID_CREDENTIALS"

    unknown_email = await api_client.post(
        "/api/auth/login",
        json={"email": "nobody@example.com", "password": "StrongPass123"},
    )
    assert unknown_email.status_code == 401
    assert unknown_email.json()["error"]["code"] == "INVALID_CREDENTIALS"

    # Missing, malformed, tampered, and expired tokens return 401.
    assert (await api_client.get("/api/auth/me")).status_code == 401
    assert (
        await api_client.get("/api/auth/me", headers={"Authorization": "Basic abc"})
    ).status_code == 401
    assert (
        await api_client.get("/api/auth/me", headers={"Authorization": "Bearer not.a.jwt"})
    ).status_code == 401

    header, body, sig = token.split(".")
    tampered = f"{header}.{body}.{'X' if sig[0] != 'X' else 'Y'}{sig[1:]}"
    assert (
        await api_client.get("/api/auth/me", headers={"Authorization": f"Bearer {tampered}"})
    ).status_code == 401

    expired_token, _ = mint_access_token(
        user_id,
        Settings(database_url=test_db_url, jwt_secret=TEST_JWT_SECRET),
        ttl_minutes=1,
        now=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    assert (
        await api_client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {expired_token}"},
        )
    ).status_code == 401

    # Deleting user from PostgreSQL immediately invalidates previously issued JWT.
    await db_session.execute(delete(User).where(User.id == user_id))
    await db_session.commit()
    after_delete = await api_client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert after_delete.status_code == 401
