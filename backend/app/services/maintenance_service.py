"""Safe retention cleanup for expired confirmations, revoked tokens, and eval users (F-24).

Usage:
    python -m app.services.maintenance_service
    python -m app.services.maintenance_service --eval-max-age-minutes 120 --batch-size 500
"""

import argparse
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
import sys
import time

from sqlalchemy import and_, delete, exists, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.db import build_session_factory
from app.core.logging import redact_log_text
from app.models.order import Order, OrderConfirmation
from app.models.user import RevokedToken
from app.services.eval_auth_service import cleanup_expired_eval_users


@dataclass(frozen=True)
class MaintenanceCleanupSummary:
    """Verified row counts purged by maintenance cleanup."""

    deleted_confirmations: int
    deleted_revoked_tokens: int
    deleted_eval_users: int


async def _resolve_utc_now(session: AsyncSession, now: datetime | None) -> datetime:
    if now is not None:
        return now.astimezone(timezone.utc)
    db_now = (
        await session.execute(text("SELECT clock_timestamp() AT TIME ZONE 'UTC'"))
    ).scalar_one()
    return (
        db_now.replace(tzinfo=timezone.utc)
        if db_now.tzinfo is None
        else db_now.astimezone(timezone.utc)
    )


async def cleanup_expired_confirmations(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    batch_size: int = 500,
) -> int:
    """Safely delete expired/invalidated `order_confirmations` not referenced by any Order.

    Invariants:
    - Never deletes active unexpired `PENDING` confirmations (`expires_at > now_utc`).
    - Never deletes any `CONSUMED` confirmation or any confirmation referenced by
      `orders.confirmation_id` (`NOT EXISTS`), preserving historical order integrity.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1.")

    now_utc = await _resolve_utc_now(session, now)
    referenced_by_order = exists(
        select(Order.id).where(Order.confirmation_id == OrderConfirmation.id)
    )
    eligible = and_(
        or_(
            OrderConfirmation.status.in_(("EXPIRED", "INVALIDATED")),
            and_(
                OrderConfirmation.status == "PENDING",
                OrderConfirmation.expires_at <= now_utc,
            ),
        ),
        ~referenced_by_order,
    )

    total_deleted = 0
    try:
        while True:
            ids = list(
                (
                    await session.execute(
                        select(OrderConfirmation.id)
                        .where(eligible)
                        .order_by(OrderConfirmation.created_at.asc(), OrderConfirmation.id.asc())
                        .limit(batch_size)
                    )
                )
                .scalars()
                .all()
            )
            if not ids:
                break

            res = await session.execute(
                delete(OrderConfirmation)
                .where(OrderConfirmation.id.in_(ids), ~referenced_by_order)
                .returning(OrderConfirmation.id)
            )
            deleted = len(res.scalars().all())
            await session.commit()
            total_deleted += deleted
            if deleted < batch_size:
                break
    except Exception:
        await session.rollback()
        raise

    return total_deleted


async def cleanup_expired_revoked_tokens(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    batch_size: int = 500,
) -> int:
    """Safely delete expired `revoked_tokens` whose JWT `exp` has already elapsed.

    Tokens with `expires_at > now_utc` remain in `revoked_tokens` so they stay
    rejected until their cryptographic expiry.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1.")

    now_utc = await _resolve_utc_now(session, now)
    total_deleted = 0
    try:
        while True:
            jtis = list(
                (
                    await session.execute(
                        select(RevokedToken.jti)
                        .where(RevokedToken.expires_at <= now_utc)
                        .order_by(RevokedToken.expires_at.asc(), RevokedToken.jti.asc())
                        .limit(batch_size)
                    )
                )
                .scalars()
                .all()
            )
            if not jtis:
                break

            res = await session.execute(
                delete(RevokedToken)
                .where(RevokedToken.jti.in_(jtis), RevokedToken.expires_at <= now_utc)
                .returning(RevokedToken.jti)
            )
            deleted = len(res.scalars().all())
            await session.commit()
            total_deleted += deleted
            if deleted < batch_size:
                break
    except Exception:
        await session.rollback()
        raise

    return total_deleted


async def run_maintenance_cleanup(
    session: AsyncSession,
    *,
    eval_max_age_minutes: int = 120,
    now: datetime | None = None,
    batch_size: int = 500,
) -> MaintenanceCleanupSummary:
    """Run all safe periodic retention cleanups in deterministic order."""
    now_utc = await _resolve_utc_now(session, now)
    deleted_eval_users = await cleanup_expired_eval_users(
        session,
        max_age_minutes=eval_max_age_minutes,
        now=now_utc,
        batch_size=batch_size,
    )
    deleted_confirmations = await cleanup_expired_confirmations(
        session,
        now=now_utc,
        batch_size=batch_size,
    )
    deleted_revoked_tokens = await cleanup_expired_revoked_tokens(
        session,
        now=now_utc,
        batch_size=batch_size,
    )
    return MaintenanceCleanupSummary(
        deleted_confirmations=deleted_confirmations,
        deleted_revoked_tokens=deleted_revoked_tokens,
        deleted_eval_users=deleted_eval_users,
    )


async def _run_cli(database_url: str, eval_max_age_minutes: int, batch_size: int) -> MaintenanceCleanupSummary:
    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = build_session_factory(engine)
    try:
        async with session_factory() as session:
            return await run_maintenance_cleanup(
                session,
                eval_max_age_minutes=eval_max_age_minutes,
                batch_size=batch_size,
            )
    finally:
        await engine.dispose()


def main() -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="Safely purge expired confirmations, revoked tokens, and expired eval users."
    )
    parser.add_argument(
        "--eval-max-age-minutes",
        type=int,
        default=settings.eval_token_ttl_minutes,
    )
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--database-url", type=str, default=settings.database_url)
    parser.add_argument(
        "--lock-file",
        type=str,
        default=os.environ.get("MAINTENANCE_LOCK_FILE", ""),
        help="Optional flock path preventing overlapping maintenance runs (O-8).",
    )
    args = parser.parse_args()

    started = time.perf_counter()
    lock_fh = None
    if args.lock_file:
        lock_dir = os.path.dirname(os.path.abspath(args.lock_file))
        if lock_dir:
            os.makedirs(lock_dir, exist_ok=True)
        lock_fd = os.open(args.lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        lock_fh = os.fdopen(lock_fd, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            print(
                json.dumps(
                    {
                        "event": "maintenance_cleanup",
                        "status": "locked",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "duration_seconds": round(time.perf_counter() - started, 4),
                        "error": "Another maintenance cleanup run is already holding the lock.",
                    },
                    sort_keys=True,
                )
            )
            return 4

    try:
        summary = asyncio.run(
            _run_cli(args.database_url, args.eval_max_age_minutes, args.batch_size)
        )
        duration = round(time.perf_counter() - started, 4)
        payload = {
            "event": "maintenance_cleanup",
            "status": "ok",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "duration_seconds": duration,
            **asdict(summary),
        }
        print(json.dumps(payload, sort_keys=True))
        return 0
    except Exception as exc:
        duration = round(time.perf_counter() - started, 4)
        print(
            json.dumps(
                {
                    "event": "maintenance_cleanup",
                    "status": "failed",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "duration_seconds": duration,
                    "error_type": type(exc).__name__,
                    "error": redact_log_text(str(exc)),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()


if __name__ == "__main__":
    raise SystemExit(main())
