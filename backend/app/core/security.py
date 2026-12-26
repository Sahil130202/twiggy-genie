"""Argon2id password security, password policy, and reusable HS256 JWT verification."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import secrets
import uuid

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import status
import jwt
from jwt import InvalidTokenError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.models.user import RevokedToken, User

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
MIN_JWT_SECRET_LENGTH = 32
_MIN_PRODUCTION_SECRET_UNIQUE_CHARS = 8
_KNOWN_COMMITTED_SECRETS: frozenset[str] = frozenset(
    {
        "dev-only-jwt-signing-secret-replace-before-production-32b",
        "m6-evaluation-harness-only-jwt-secret-key-not-for-production-0001",
        "unit-and-integration-test-only-jwt-secret-key-64-bytes-long-0001",
    }
)
_KNOWN_INSECURE_PREFIXES: tuple[str, ...] = (
    "change-me",
    "changeme",
    "secret",
    "password",
    "test-secret",
    "dev-only",
    "dev-",
    "development",
    "local-",
    "example",
    "placeholder",
    "default-",
    "insecure",
    "dummy",
    "sample",
)
_KNOWN_INSECURE_SUBSTRINGS: tuple[str, ...] = (
    "dev-only",
    "replace-before-production",
    "replace-in-production",
    "not-for-production",
    "change-me",
    "changeme",
    "placeholder",
    "twiggy_dev",
    "test-only",
    "example-secret",
)

_password_hasher = PasswordHasher(type=Type.ID)
# Precomputed Argon2id dummy hash used for constant-time login rejection when user not found.
_DUMMY_PASSWORD_HASH = _password_hasher.hash("TwiggyDummyConstantTime9!")


@dataclass(frozen=True)
class TokenClaims:
    """Verified JWT claims extracted from a signed Bearer token."""

    user_id: uuid.UUID
    issuer: str
    issued_at: datetime
    expires_at: datetime
    jti: str


def validate_password_policy(password: str) -> str:
    """Enforce documented password complexity policy.

    Policy:
    - 8 to 128 characters
    - At least one uppercase ASCII letter, one lowercase ASCII letter, and one digit
    - Not composed solely of whitespace
    """
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(
            f"Password must be at least {PASSWORD_MIN_LENGTH} characters long."
        )
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ValueError(
            f"Password must be at most {PASSWORD_MAX_LENGTH} characters long."
        )
    if password.strip() == "":
        raise ValueError("Password must not be blank.")
    if not any(ch.isupper() for ch in password):
        raise ValueError("Password must include at least one uppercase letter.")
    if not any(ch.islower() for ch in password):
        raise ValueError("Password must include at least one lowercase letter.")
    if not any(ch.isdigit() for ch in password):
        raise ValueError("Password must include at least one digit.")
    return password


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _password_hasher.hash(password)


def generate_unusable_password_hash() -> str:
    """Generate an Argon2id hash of high-entropy random bytes for non-loginable eval users."""
    return _password_hasher.hash(secrets.token_urlsafe(32))


def verify_password(password: str, password_hash: str) -> bool:
    """Verify plaintext password against stored Argon2id hash."""
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def verify_dummy_password(password: str) -> None:
    """Run constant-time dummy verification when email does not exist."""
    verify_password(password, _DUMMY_PASSWORD_HASH)


async def hash_password_async(password: str) -> str:
    """Offload CPU-bound Argon2id hashing off the asyncio event loop (F-07)."""
    return await asyncio.to_thread(hash_password, password)


async def generate_unusable_password_hash_async() -> str:
    """Offload Argon2id hashing for eval-user creation off the event loop (F-07)."""
    return await asyncio.to_thread(generate_unusable_password_hash)


async def verify_password_async(password: str, password_hash: str) -> bool:
    """Offload CPU-bound Argon2id verification off the asyncio event loop (F-07)."""
    return await asyncio.to_thread(verify_password, password, password_hash)


async def verify_dummy_password_async(password: str) -> None:
    """Offload constant-time dummy Argon2id verification off the event loop (F-07)."""
    await asyncio.to_thread(verify_dummy_password, password)


def _validate_strong_production_secret(secret: str) -> str:
    """Validate that a secret is strong and non-placeholder for production use."""
    stripped = secret.strip() if secret else ""
    if len(stripped) < MIN_JWT_SECRET_LENGTH:
        raise AppError(
            code="SERVER_MISCONFIGURED",
            message="Authentication service is not properly configured.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    lowered = stripped.lower()
    if (
        lowered in _KNOWN_COMMITTED_SECRETS
        or any(lowered.startswith(prefix) for prefix in _KNOWN_INSECURE_PREFIXES)
        or any(marker in lowered for marker in _KNOWN_INSECURE_SUBSTRINGS)
        or len(set(stripped)) < _MIN_PRODUCTION_SECRET_UNIQUE_CHARS
    ):
        raise AppError(
            code="SERVER_MISCONFIGURED",
            message="Authentication service is not properly configured.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    return secret


def require_jwt_secret(settings: Settings) -> str:
    """Validate and return configured JWT signing secret (never falls back to hardcoded secret).

    In production (`ENVIRONMENT=production` / `prod`), additionally rejects:
    - Any known committed development/test/evaluation secrets.
    - Development/placeholder prefixes or substrings (including `dev-only` and
      `replace-before-production`).
    - Trivially low-entropy repeated-character secrets (< 8 unique characters).
    """
    secret = settings.jwt_secret
    if not secret or len(secret.strip()) < MIN_JWT_SECRET_LENGTH:
        raise AppError(
            code="SERVER_MISCONFIGURED",
            message="Authentication service is not properly configured.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    if settings.is_production:
        return _validate_strong_production_secret(secret)
    return secret


def require_eval_token_header_secret(settings: Settings) -> str:
    """Require a strong non-empty EVAL_TOKEN_HEADER_SECRET when eval endpoint is enabled in production."""
    return _validate_strong_production_secret(settings.eval_token_header_secret).strip()


def mint_access_token(
    user_id: uuid.UUID,
    settings: Settings,
    *,
    ttl_minutes: int | None = None,
    now: datetime | None = None,
) -> tuple[str, int]:
    """Mint a signed HS256 JWT with sub, iss, iat, exp, and jti claims.

    Returns (encoded_token, expires_in_seconds).
    """
    if settings.jwt_algorithm != "HS256":
        raise AppError(
            code="SERVER_MISCONFIGURED",
            message="Unsupported JWT signing algorithm configured.",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    secret = require_jwt_secret(settings)
    effective_ttl = ttl_minutes if ttl_minutes is not None else settings.jwt_access_token_ttl_minutes
    if effective_ttl < 1:
        raise ValueError("Token TTL must be at least 1 minute.")

    issued_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expires_at = issued_at + timedelta(minutes=effective_ttl)

    payload = {
        "sub": str(user_id),
        "iss": settings.jwt_issuer,
        "iat": int(issued_at.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": str(uuid.uuid4()),
    }
    encoded = jwt.encode(payload, secret, algorithm="HS256")
    return encoded, effective_ttl * 60


def decode_and_verify_token(token: str, settings: Settings) -> TokenClaims:
    """Verify HS256 signature, issuer, expiry, and required claims on a Bearer JWT."""
    secret = require_jwt_secret(settings)
    unauthorized = AppError(
        code="UNAUTHORIZED",
        message="Invalid or expired authentication token.",
        status_code=status.HTTP_401_UNAUTHORIZED,
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not token or token.count(".") != 2:
        raise unauthorized

    try:
        decoded = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            issuer=settings.jwt_issuer,
            options={"require": ["sub", "iss", "iat", "exp", "jti"]},
        )
    except InvalidTokenError as exc:
        raise unauthorized from exc

    sub_raw = decoded.get("sub")
    jti_raw = decoded.get("jti")
    iss_raw = decoded.get("iss")
    iat_raw = decoded.get("iat")
    exp_raw = decoded.get("exp")

    if (
        not isinstance(sub_raw, str)
        or not isinstance(jti_raw, str)
        or not jti_raw.strip()
        or not isinstance(iss_raw, str)
        or not isinstance(iat_raw, (int, float))
        or not isinstance(exp_raw, (int, float))
    ):
        raise unauthorized

    try:
        user_uuid = uuid.UUID(sub_raw)
    except ValueError as exc:
        raise unauthorized from exc

    return TokenClaims(
        user_id=user_uuid,
        issuer=iss_raw,
        issued_at=datetime.fromtimestamp(iat_raw, tz=timezone.utc),
        expires_at=datetime.fromtimestamp(exp_raw, tz=timezone.utc),
        jti=jti_raw,
    )


def extract_bearer_token(authorization_header: str | None) -> str:
    """Extract raw JWT from an Authorization: Bearer <token> header (reusable by MCP)."""
    unauthorized = AppError(
        code="UNAUTHORIZED",
        message="Missing or malformed Authorization Bearer token.",
        status_code=status.HTTP_401_UNAUTHORIZED,
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not authorization_header:
        raise unauthorized
    parts = authorization_header.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        raise unauthorized
    return parts[1]


async def resolve_authenticated_user(
    token: str,
    session: AsyncSession,
    settings: Settings,
) -> User:
    """Verify JWT, reject revoked `jti`s, and load the live User from PostgreSQL."""
    claims = decode_and_verify_token(token, settings)
    user = (
        await session.execute(
            select(User)
            .outerjoin(RevokedToken, RevokedToken.jti == claims.jti)
            .where(User.id == claims.user_id, RevokedToken.jti.is_(None))
        )
    ).scalar_one_or_none()
    if user is None:
        raise AppError(
            code="UNAUTHORIZED",
            message="Invalid or expired authentication token.",
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def revoke_token(
    token: str,
    session: AsyncSession,
    settings: Settings,
) -> TokenClaims:
    """Authenticate and durably revoke a Bearer JWT by persisting its `jti` (F-08)."""
    claims = decode_and_verify_token(token, settings)
    user_id = (
        await session.execute(
            select(User.id)
            .outerjoin(RevokedToken, RevokedToken.jti == claims.jti)
            .where(User.id == claims.user_id, RevokedToken.jti.is_(None))
        )
    ).scalar_one_or_none()
    if user_id is None:
        raise AppError(
            code="UNAUTHORIZED",
            message="Invalid or expired authentication token.",
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Bearer"},
        )

    stmt = (
        pg_insert(RevokedToken)
        .values(
            jti=claims.jti,
            user_id=user_id,
            expires_at=claims.expires_at,
        )
        .on_conflict_do_nothing(index_elements=["jti"])
    )
    await session.execute(stmt)
    await session.commit()
    return claims
