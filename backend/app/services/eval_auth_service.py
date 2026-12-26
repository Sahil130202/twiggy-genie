"""Mandatory POST /api/eval/token user provisioning and safe expired-user cleanup."""

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import uuid

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings, get_settings
from app.core.constants import partition_allergens
from app.core.db import build_session_factory
from app.core.security import generate_unusable_password_hash_async, mint_access_token
from app.models.user import User
from app.schemas.eval_auth import EvalTokenRequest
from app.services.profile_service import build_city_centroid_address

EVAL_USER_EMAIL_LIKE_PATTERN = "eval+%@eval.twiggy.local"


async def provision_eval_user_token(
    session: AsyncSession,
    payload: EvalTokenRequest,
    settings: Settings,
) -> str:
    """Create a brand-new isolated eval user with city-centroid address and return JWT."""
    user_id = uuid.uuid4()
    supported_allergens, unsupported_allergens = partition_allergens(payload.allergens)
    password_hash = await generate_unusable_password_hash_async()

    user = User(
        id=user_id,
        email=f"eval+{user_id}@eval.twiggy.local",
        password_hash=password_hash,
        full_name=f"Eval User {str(user_id)[:8]}",
        diet=payload.diet,
        allergens=supported_allergens,
        unsupported_allergens=unsupported_allergens,
        city=payload.city,
        budget_inr=payload.budget,
        max_spice_level=None,
        is_eval_user=True,
    )
    session.add(user)
    await session.flush()
    session.add(build_city_centroid_address(user.id, user.city))
    await session.commit()

    token, _expires_in = mint_access_token(
        user.id,
        settings,
        ttl_minutes=settings.eval_token_ttl_minutes,
    )
    return token


async def cleanup_expired_eval_users(
    session: AsyncSession,
    *,
    max_age_minutes: int,
    now: datetime | None = None,
    batch_size: int = 500,
) -> int:
    """Safely delete expired ephemeral eval users (`is_eval_user = true`).

    Safety invariants:
    - Strictly restricted to `users.is_eval_user IS TRUE` AND synthetic
      `eval+%@eval.twiggy.local` emails (never touches regular registered users).
    - Uses authoritative PostgreSQL UTC `clock_timestamp()` unless `now` is
      explicitly injected for deterministic testing.
    - Deletes in bounded batches relying on verified CASCADE foreign keys
      (`0002_fix_order_cascade_fks`), preserving `tool_audit_logs` via
      `ON DELETE SET NULL`.
    - Active (non-expired) eval users with `created_at > cutoff` are untouched.
    """
    if max_age_minutes < 1:
        raise ValueError("max_age_minutes must be at least 1.")
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1.")

    if now is not None:
        reference_now = now.astimezone(timezone.utc)
    else:
        db_now = (
            await session.execute(text("SELECT clock_timestamp() AT TIME ZONE 'UTC'"))
        ).scalar_one()
        reference_now = (
            db_now.replace(tzinfo=timezone.utc)
            if db_now.tzinfo is None
            else db_now.astimezone(timezone.utc)
        )

    cutoff = reference_now - timedelta(minutes=max_age_minutes)
    total_deleted = 0

    try:
        while True:
            expired_ids = list(
                (
                    await session.execute(
                        select(User.id)
                        .where(
                            User.is_eval_user.is_(True),
                            User.email.like(EVAL_USER_EMAIL_LIKE_PATTERN),
                            User.created_at <= cutoff,
                        )
                        .order_by(User.created_at.asc(), User.id.asc())
                        .limit(batch_size)
                    )
                )
                .scalars()
                .all()
            )
            if not expired_ids:
                break

            result = await session.execute(
                delete(User)
                .where(
                    User.id.in_(expired_ids),
                    User.is_eval_user.is_(True),
                    User.email.like(EVAL_USER_EMAIL_LIKE_PATTERN),
                )
                .returning(User.id)
            )
            deleted_count = len(result.scalars().all())
            await session.commit()
            total_deleted += deleted_count
            if deleted_count < batch_size:
                break
    except Exception:
        await session.rollback()
        raise

    return total_deleted


async def _run_cleanup_cli(database_url: str, max_age_minutes: int, batch_size: int) -> int:
    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = build_session_factory(engine)
    try:
        async with session_factory() as session:
            return await cleanup_expired_eval_users(
                session,
                max_age_minutes=max_age_minutes,
                batch_size=batch_size,
            )
    finally:
        await engine.dispose()


def main() -> None:
    """CLI entrypoint for scheduled/manual cleanup of expired evaluation users."""
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="Safely remove expired ephemeral evaluation users (is_eval_user=true)."
    )
    parser.add_argument(
        "--max-age-minutes",
        type=int,
        default=settings.eval_token_ttl_minutes,
        help="Delete eval users created at least this many minutes ago (default: eval_token_ttl_minutes).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Maximum rows deleted per transaction batch.",
    )
    parser.add_argument(
        "--database-url",
        type=str,
        default=settings.database_url,
        help="Async SQLAlchemy PostgreSQL URL.",
    )
    args = parser.parse_args()
    deleted = asyncio.run(
        _run_cleanup_cli(args.database_url, args.max_age_minutes, args.batch_size)
    )
    print(json.dumps({"deleted_eval_users": deleted, "max_age_minutes": args.max_age_minutes}))


if __name__ == "__main__":
    main()
