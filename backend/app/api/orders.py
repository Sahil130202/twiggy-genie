"""Authenticated order preview, placement, tracking & cancellation REST routes (Phase 3C)."""

import uuid

from fastapi import APIRouter, Body, Query, Request, status

from app.api.deps import CurrentUserDep, DbSessionDep, SettingsDep
from app.core.rate_limit import AsyncRateLimiter
from app.schemas.order import (
    OrderCancelRequest,
    OrderListResponse,
    OrderPlaceRequest,
    OrderPreviewRequest,
    OrderPreviewResponse,
    OrderResponse,
)
from app.services.lifecycle_service import ClockFn
from app.services.order_service import (
    cancel_order,
    get_order,
    list_orders,
    place_order,
    preview_order,
)

router = APIRouter(prefix="/api/orders", tags=["orders"])


def _get_clock(request: Request) -> ClockFn | None:
    """Optional injectable UTC clock on app.state (None -> PostgreSQL NOW())."""
    return getattr(request.app.state, "clock", None)


@router.post(
    "/preview",
    response_model=OrderPreviewResponse,
    status_code=status.HTTP_200_OK,
)
async def preview_order_endpoint(
    request: Request,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
    payload: OrderPreviewRequest = Body(default_factory=OrderPreviewRequest),
) -> OrderPreviewResponse:
    """Validate the authenticated user's cart and issue a 5-minute single-use confirmation ID."""
    preview_limiter: AsyncRateLimiter = (
        request.app.state.order_preview_user_rate_limiter
    )
    await preview_limiter.check_or_raise_async(f"preview:user:{current_user.id}")

    return await preview_order(
        session,
        current_user,
        payload,
        settings=settings,
        clock=_get_clock(request),
    )


@router.post(
    "",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
)
async def place_order_endpoint(
    request: Request,
    payload: OrderPlaceRequest,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
) -> OrderResponse:
    """Atomically verify confirmation_id, snapshot hash, safety, and acks, then place the order."""
    return await place_order(
        session,
        current_user,
        payload,
        settings=settings,
        clock=_get_clock(request),
    )


@router.get(
    "",
    response_model=OrderListResponse,
    status_code=status.HTTP_200_OK,
)
async def list_orders_endpoint(
    request: Request,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> OrderListResponse:
    """List the authenticated user's historical orders with bounded pagination."""
    return await list_orders(
        session,
        current_user,
        settings=settings,
        clock=_get_clock(request),
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{order_id}",
    response_model=OrderResponse,
    status_code=status.HTTP_200_OK,
)
async def get_order_endpoint(
    order_id: uuid.UUID,
    request: Request,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
) -> OrderResponse:
    """Track a single owned order, advancing its simulated lifecycle deterministically."""
    return await get_order(
        session,
        current_user,
        order_id,
        settings=settings,
        clock=_get_clock(request),
    )


@router.post(
    "/{order_id}/cancel",
    response_model=OrderResponse,
    status_code=status.HTTP_200_OK,
)
async def cancel_order_endpoint(
    order_id: uuid.UUID,
    request: Request,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
    payload: OrderCancelRequest | None = Body(default=None),
) -> OrderResponse:
    """Cancel an owned order strictly within the PLACED or ACCEPTED window."""
    return await cancel_order(
        session,
        current_user,
        order_id,
        payload,
        settings=settings,
        clock=_get_clock(request),
    )
