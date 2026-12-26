"""Deterministic, row-locked order lifecycle simulator and cancellation handler.

Progression sequence (strictly ordered, never skipping stages):
    PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED

Terminal states:
    DELIVERED, CANCELLED

Cancellation window:
    Allowed ONLY while current status (after advancing up to authoritative UTC
    now) is PLACED or ACCEPTED. Rejected with 409 ORDER_NOT_CANCELLABLE in
    PREPARING, OUT_FOR_DELIVERY, DELIVERED, or already CANCELLED.

Timing policy (configurable via Settings):
    - ACCEPTED:         placed_at + order_stage_accepted_sec   (default 15s)
    - PREPARING:        placed_at + order_stage_preparing_sec  (default 30s)
    - OUT_FOR_DELIVERY: placed_at + order_stage_ofd_sec        (default 60s)
    - DELIVERED:        placed_at + order_stage_delivered_sec  (default 90s)
"""

from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.order import Order, OrderStatusEvent

ClockFn = Callable[[], datetime]

CANCELLABLE_STATUSES: frozenset[str] = frozenset({"PLACED", "ACCEPTED"})
TERMINAL_STATUSES: frozenset[str] = frozenset({"DELIVERED", "CANCELLED"})

# Canonical causal ordering used as deterministic tie-breaker when two events
# share an identical occurred_at timestamp (e.g., cancel at exact PLACED/ACCEPTED time).
LIFECYCLE_STATUS_RANK: dict[str, int] = {
    "PLACED": 0,
    "ACCEPTED": 1,
    "PREPARING": 2,
    "OUT_FOR_DELIVERY": 3,
    "DELIVERED": 4,
    "CANCELLED": 5,
}

_STAGE_NOTES: dict[str, str] = {
    "ACCEPTED": "Restaurant accepted the order.",
    "PREPARING": "Kitchen is preparing your order.",
    "OUT_FOR_DELIVERY": "Order is out for delivery.",
    "DELIVERED": "Order delivered.",
}


async def get_authoritative_utc_now(
    session: AsyncSession,
    clock: ClockFn | None = None,
) -> datetime:
    """Return authoritative UTC timestamp from injected clock (tests) or PostgreSQL NOW()."""
    if clock is not None:
        dt = clock()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    db_now: datetime = (await session.execute(select(func.now()))).scalar_one()
    if db_now.tzinfo is None:
        return db_now.replace(tzinfo=timezone.utc)
    return db_now.astimezone(timezone.utc)


def get_lifecycle_schedule(settings: Settings) -> tuple[tuple[str, int], ...]:
    """Return strictly ordered (status, offset_seconds_from_placed_at) schedule."""
    schedule = (
        ("ACCEPTED", settings.order_stage_accepted_sec),
        ("PREPARING", settings.order_stage_preparing_sec),
        ("OUT_FOR_DELIVERY", settings.order_stage_ofd_sec),
        ("DELIVERED", settings.order_stage_delivered_sec),
    )
    offsets = [offset for _, offset in schedule]
    if not (offsets[0] < offsets[1] < offsets[2] < offsets[3]):
        raise ValueError(
            "Order lifecycle stage offsets must be strictly increasing "
            f"(got {offsets})."
        )
    return schedule


def has_due_lifecycle_transition(
    order: Order,
    *,
    now_utc: datetime,
    settings: Settings,
) -> bool:
    """Return True if a non-terminal order is due for at least one lifecycle transition.

    Used by read-only endpoints (`GET /api/orders`, `GET /api/orders/{id}`) to
    avoid acquiring `FOR UPDATE` row locks or opening write transactions for
    terminal orders or active orders between scheduled stage timestamps (F-19).
    """
    if order.status in TERMINAL_STATUSES:
        return False

    current_rank = LIFECYCLE_STATUS_RANK.get(order.status, -1)
    placed_at_utc = (
        order.placed_at.replace(tzinfo=timezone.utc)
        if order.placed_at.tzinfo is None
        else order.placed_at.astimezone(timezone.utc)
    )
    for stage_status, offset_sec in get_lifecycle_schedule(settings):
        stage_time = placed_at_utc + timedelta(seconds=offset_sec)
        if now_utc < stage_time:
            break
        if LIFECYCLE_STATUS_RANK[stage_status] > current_rank:
            return True
    return False


async def advance_locked_order_lifecycle(
    session: AsyncSession,
    order: Order,
    *,
    now_utc: datetime,
    settings: Settings,
    existing_statuses: set[str] | None = None,
) -> bool:
    """Advance a FOR-UPDATE locked order deterministically up to `now_utc`.

    Never skips intermediate stages and never inserts duplicate status events.
    Accepts optional preloaded `existing_statuses` (batch-fetched across orders
    in `list_orders`) to prevent N+1 queries on `order_status_events` (F-19).
    Returns True if any transition was persisted on this call.
    """
    if order.status in TERMINAL_STATUSES:
        return False

    if existing_statuses is None:
        known_statuses = set(
            (
                await session.execute(
                    select(OrderStatusEvent.status).where(
                        OrderStatusEvent.order_id == order.id
                    )
                )
            )
            .scalars()
            .all()
        )
    else:
        known_statuses = existing_statuses

    placed_at_utc = (
        order.placed_at.replace(tzinfo=timezone.utc)
        if order.placed_at.tzinfo is None
        else order.placed_at.astimezone(timezone.utc)
    )

    advanced = False
    for stage_status, offset_sec in get_lifecycle_schedule(settings):
        stage_time = placed_at_utc + timedelta(seconds=offset_sec)
        if now_utc < stage_time:
            break
        if stage_status not in known_statuses:
            session.add(
                OrderStatusEvent(
                    order_id=order.id,
                    status=stage_status,
                    note=_STAGE_NOTES[stage_status],
                    occurred_at=stage_time,
                )
            )
            known_statuses.add(stage_status)
            order.status = stage_status
            order.updated_at = now_utc
            advanced = True

    return advanced
