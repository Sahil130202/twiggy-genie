"""Security unit tests: Argon2id, password policy, JWT claims, allergens, rate limiting."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid

import jwt
from pydantic import ValidationError
import pytest

from app.core.config import Settings
from app.core.constants import SUPPORTED_ALLERGENS, partition_allergens
from app.core.errors import AppError
from app.core.rate_limit import SlidingWindowRateLimiter, get_client_ip
from app.core.security import (
    decode_and_verify_token,
    extract_bearer_token,
    hash_password,
    mint_access_token,
    require_jwt_secret,
    validate_password_policy,
    verify_password,
)

UNIT_SECRET = "unit-test-only-signing-secret-must-be-at-least-32-chars-long-999"


def _settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "jwt_secret": UNIT_SECRET,
        "environment": "test",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_argon2id_hash_verify_and_wrong_password() -> None:
    pw_hash = hash_password("StrongPass123")
    assert pw_hash.startswith("$argon2id$")
    assert verify_password("StrongPass123", pw_hash) is True
    assert verify_password("WrongPass123", pw_hash) is False
    assert verify_password("StrongPass123", "not-a-valid-hash") is False


@pytest.mark.parametrize(
    "bad_password",
    [
        "Short1A",  # < 8 chars
        "alllowercase1",  # missing uppercase
        "ALLUPPERCASE1",  # missing lowercase
        "NoDigitsHere",  # missing digit
        "        ",  # blank
        "A1a" + ("x" * 126),  # > 128 chars
    ],
)
def test_password_policy_rejects_weak_passwords(bad_password: str) -> None:
    with pytest.raises(ValueError):
        validate_password_policy(bad_password)


def test_password_policy_accepts_strong_passwords() -> None:
    assert validate_password_policy("ValidPass1") == "ValidPass1"
    assert validate_password_policy("TéstPässw0rd!@#") == "TéstPässw0rd!@#"


def test_jwt_mint_and_verify_claims() -> None:
    settings = _settings(jwt_access_token_ttl_minutes=45)
    uid = uuid.uuid4()
    token, expires_in = mint_access_token(uid, settings)
    assert expires_in == 45 * 60

    claims = decode_and_verify_token(token, settings)
    assert claims.user_id == uid
    assert claims.issuer == "twiggy-genie"
    assert claims.jti
    assert claims.expires_at > claims.issued_at


def test_jwt_rejects_expired_token() -> None:
    settings = _settings()
    uid = uuid.uuid4()
    past = datetime.now(timezone.utc) - timedelta(minutes=10)
    token, _ = mint_access_token(uid, settings, ttl_minutes=1, now=past)

    with pytest.raises(AppError) as exc_info:
        decode_and_verify_token(token, settings)
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == "UNAUTHORIZED"


def test_jwt_rejects_bad_signature_and_tampered_payload() -> None:
    settings = _settings()
    other_settings = _settings(
        jwt_secret="different-signing-secret-that-must-fail-verification-at-least-32b"
    )
    token, _ = mint_access_token(uuid.uuid4(), settings)

    # Wrong signing key
    with pytest.raises(AppError) as exc_info:
        decode_and_verify_token(token, other_settings)
    assert exc_info.value.status_code == 401

    # Tampered signature segment
    header, payload, sig = token.split(".")
    tampered = f"{header}.{payload}.{'A' if sig[0] != 'A' else 'B'}{sig[1:]}"
    with pytest.raises(AppError) as exc_info2:
        decode_and_verify_token(tampered, settings)
    assert exc_info2.value.status_code == 401


def test_jwt_rejects_missing_claims_wrong_issuer_and_non_uuid_sub() -> None:
    settings = _settings()
    now = int(datetime.now(timezone.utc).timestamp())

    # Missing jti
    no_jti = jwt.encode(
        {"sub": str(uuid.uuid4()), "iss": "twiggy-genie", "iat": now, "exp": now + 600},
        UNIT_SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AppError) as exc_jti:
        decode_and_verify_token(no_jti, settings)
    assert exc_jti.value.status_code == 401

    # Wrong issuer
    wrong_iss = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "iss": "other-issuer",
            "iat": now,
            "exp": now + 600,
            "jti": str(uuid.uuid4()),
        },
        UNIT_SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AppError) as exc_iss:
        decode_and_verify_token(wrong_iss, settings)
    assert exc_iss.value.status_code == 401

    # Non-UUID sub
    bad_sub = jwt.encode(
        {
            "sub": "not-a-uuid",
            "iss": "twiggy-genie",
            "iat": now,
            "exp": now + 600,
            "jti": str(uuid.uuid4()),
        },
        UNIT_SECRET,
        algorithm="HS256",
    )
    with pytest.raises(AppError) as exc_sub:
        decode_and_verify_token(bad_sub, settings)
    assert exc_sub.value.status_code == 401


def test_jwt_secret_rejects_empty_short_and_production_placeholders() -> None:
    with pytest.raises(AppError) as exc_empty:
        require_jwt_secret(_settings(jwt_secret=""))
    assert exc_empty.value.status_code == 500

    with pytest.raises(AppError) as exc_short:
        require_jwt_secret(_settings(jwt_secret="too-short"))
    assert exc_short.value.status_code == 500

    # All known placeholders, dev-only strings, committed secrets, and low-entropy strings
    # must be rejected in production ("production" and "prod").
    bad_prod_secrets = [
        "change-me-to-a-long-random-secret-at-least-32-chars",
        "dev-only-jwt-signing-secret-replace-before-production-32b",
        "m6-evaluation-harness-only-jwt-secret-key-not-for-production-0001",
        "unit-and-integration-test-only-jwt-secret-key-64-bytes-long-0001",
        "my-app-replace-before-production-key-9876543210",
        "local-super-secret-value-for-testing-1234567890",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "0123012301230123012301230123012301230123",
    ]
    for env_name in ("production", "prod", " Production "):
        for bad_secret in bad_prod_secrets:
            with pytest.raises(AppError) as exc_prod:
                require_jwt_secret(
                    _settings(environment=env_name, jwt_secret=bad_secret)
                )
            assert exc_prod.value.status_code == 500
            assert exc_prod.value.code == "SERVER_MISCONFIGURED"

    # Explicit development environment still accepts the documented dev placeholder.
    dev_secret = "dev-only-jwt-signing-secret-replace-before-production-32b"
    assert (
        require_jwt_secret(_settings(environment="development", jwt_secret=dev_secret))
        == dev_secret
    )

    # Production accepts a genuinely high-entropy generated secret.
    strong_prod_secret = "f3a9d71b4e82c05691a4f7e2b3d8c6a109e5427f8c3a6b1d9e0f2a4c7b8e1d35"
    assert (
        require_jwt_secret(
            _settings(environment="production", jwt_secret=strong_prod_secret)
        )
        == strong_prod_secret
    )


def test_eval_token_ttl_hard_max_120_minutes() -> None:
    with pytest.raises(ValidationError):
        Settings(eval_token_ttl_minutes=121)


def test_extract_bearer_token_validation() -> None:
    assert extract_bearer_token("Bearer abc.def.ghi") == "abc.def.ghi"
    assert extract_bearer_token("bearer abc.def.ghi") == "abc.def.ghi"
    for bad in (None, "", "Basic xyz", "Bearer", "Bearer a b"):
        with pytest.raises(AppError) as exc_info:
            extract_bearer_token(bad)
        assert exc_info.value.status_code == 401


def test_allergen_partitioning_canonical_vs_unsupported() -> None:
    supported, unsupported = partition_allergens(
        ["Peanut", "Tree Nut", "dairy", "PEANUT", "Fish", "sesame-seed", "mustard"]
    )
    assert supported == ["dairy", "peanut", "tree_nut"]
    assert unsupported == ["fish", "mustard", "sesame_seed"]

    all_sup, none_unsup = partition_allergens(list(SUPPORTED_ALLERGENS))
    assert all_sup == sorted(SUPPORTED_ALLERGENS)
    assert none_unsup == []

    with pytest.raises(ValueError):
        partition_allergens(["   "])


def test_rate_limiter_and_trusted_proxy_ip_extraction() -> None:
    # Untrusted peer cannot spoof X-Forwarded-For
    req_untrusted = SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.10"),
        headers={"x-forwarded-for": "198.51.100.99"},
    )
    assert get_client_ip(req_untrusted, frozenset({"10.0.0.1"})) == "203.0.113.10"

    # Trusted proxy honors rightmost untrusted hop
    req_trusted = SimpleNamespace(
        client=SimpleNamespace(host="10.0.0.1"),
        headers={"x-forwarded-for": "198.51.100.7, 198.51.100.8"},
    )
    assert get_client_ip(req_trusted, frozenset({"10.0.0.1"})) == "198.51.100.8"

    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60)
    limiter.check_or_raise("ip-1", now=100.0)
    limiter.check_or_raise("ip-1", now=110.0)
    with pytest.raises(AppError) as exc_rl:
        limiter.check_or_raise("ip-1", now=120.0)
    assert exc_rl.value.status_code == 429
    assert exc_rl.value.code == "RATE_LIMIT_EXCEEDED"
    assert int(exc_rl.value.headers["Retry-After"]) >= 1

    # Window slides past first timestamp
    limiter.check_or_raise("ip-1", now=161.0)
