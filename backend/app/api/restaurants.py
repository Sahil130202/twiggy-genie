"""Authenticated restaurant search and menu catalog routes."""

from typing import Annotated

from fastapi import APIRouter, Path, Query, status

from app.api.deps import CurrentUserDep, DbSessionDep
from app.schemas.catalog import (
    RestaurantMenuParams,
    RestaurantMenuResponse,
    RestaurantSearchParams,
    RestaurantSearchResponse,
)
from app.services.catalog_service import get_restaurant_menu, search_restaurants

router = APIRouter(prefix="/api/restaurants", tags=["catalog"])


@router.get(
    "",
    response_model=RestaurantSearchResponse,
    status_code=status.HTTP_200_OK,
)
async def search_restaurants_endpoint(
    params: Annotated[RestaurantSearchParams, Query()],
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> RestaurantSearchResponse:
    """Search restaurants using all 8 required filters with profile-enforced safety and ETA."""
    return await search_restaurants(session, current_user, params)


@router.get(
    "/{restaurant_id}/menu",
    response_model=RestaurantMenuResponse,
    status_code=status.HTTP_200_OK,
)
async def get_restaurant_menu_endpoint(
    restaurant_id: Annotated[str, Path(min_length=1, max_length=64)],
    params: Annotated[RestaurantMenuParams, Query()],
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> RestaurantMenuResponse:
    """Return a restaurant's menu with per-dish safety assessments and deterministic ETAs."""
    return await get_restaurant_menu(session, current_user, restaurant_id, params)
