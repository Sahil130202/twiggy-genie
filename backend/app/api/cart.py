"""Authenticated persistent cart REST routes (Phase 3B)."""

from typing import Annotated

from fastapi import APIRouter, Path, status

from app.api.deps import CurrentUserDep, DbSessionDep, SettingsDep
from app.schemas.cart import (
    CartItemAddRequest,
    CartItemUpdateRequest,
    CartResponse,
)
from app.services.cart_service import (
    add_cart_item,
    clear_cart,
    get_cart,
    remove_cart_item,
    update_cart_item_quantity,
)

router = APIRouter(prefix="/api/cart", tags=["cart"])


@router.get(
    "",
    response_model=CartResponse,
    status_code=status.HTTP_200_OK,
)
async def get_cart_endpoint(
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
) -> CartResponse:
    """Retrieve the authenticated user's cart with live DB prices and safety checks."""
    return await get_cart(
        session,
        current_user,
        high_value_threshold_inr=settings.high_value_threshold_inr,
    )


@router.post(
    "/items",
    response_model=CartResponse,
    status_code=status.HTTP_200_OK,
)
async def add_cart_item_endpoint(
    payload: CartItemAddRequest,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
) -> CartResponse:
    """Add, increment, or replace a dish in the authenticated user's cart."""
    return await add_cart_item(
        session,
        current_user,
        payload,
        high_value_threshold_inr=settings.high_value_threshold_inr,
    )


@router.patch(
    "/items/{dish_id}",
    response_model=CartResponse,
    status_code=status.HTTP_200_OK,
)
async def update_cart_item_endpoint(
    dish_id: Annotated[str, Path(min_length=1, max_length=64)],
    payload: CartItemUpdateRequest,
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
) -> CartResponse:
    """Set the absolute quantity (1-50) for a dish in the authenticated user's cart."""
    return await update_cart_item_quantity(
        session,
        current_user,
        dish_id,
        payload,
        high_value_threshold_inr=settings.high_value_threshold_inr,
    )


@router.delete(
    "/items/{dish_id}",
    response_model=CartResponse,
    status_code=status.HTTP_200_OK,
)
async def remove_cart_item_endpoint(
    dish_id: Annotated[str, Path(min_length=1, max_length=64)],
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
) -> CartResponse:
    """Remove a single dish from the authenticated user's cart."""
    return await remove_cart_item(
        session,
        current_user,
        dish_id,
        high_value_threshold_inr=settings.high_value_threshold_inr,
    )


@router.delete(
    "",
    response_model=CartResponse,
    status_code=status.HTTP_200_OK,
)
async def clear_cart_endpoint(
    current_user: CurrentUserDep,
    session: DbSessionDep,
    settings: SettingsDep,
) -> CartResponse:
    """Remove all items from the authenticated user's cart."""
    return await clear_cart(
        session,
        current_user,
        high_value_threshold_inr=settings.high_value_threshold_inr,
    )
