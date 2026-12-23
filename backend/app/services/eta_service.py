"""Deterministic Haversine ETA service using the single project-wide formula.

Unified ETA specification (ARCHITECTURE.md Section 5.5):
- Earth radius: R = 6371.0 km
- travel_minutes = max(5, round(haversine_km * 2.5) + 3)
- Single dish: eta_minutes = dish.prep_minutes + travel_minutes
- Multi-item cart/order: eta_minutes = max(prep_minutes) + travel_minutes

Delivery coordinates are always resolved server-side from an authenticated user's
owned UserAddress or the authoritative CITY_CENTROIDS fallback—never from
arbitrary client-supplied coordinates.
"""

from collections.abc import Sequence
from dataclasses import dataclass
import math
from typing import Literal
import uuid

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import CITY_CENTROIDS
from app.core.errors import AppError
from app.models.user import User, UserAddress

EARTH_RADIUS_KM: float = 6371.0
MINUTES_PER_KM: float = 2.5
PICKUP_BUFFER_MINUTES: int = 3
MIN_TRAVEL_MINUTES: int = 5

CoordinateSource = Literal["selected_address", "default_address", "city_centroid"]


@dataclass(frozen=True, slots=True)
class DeliveryDestination:
    """Server-resolved delivery coordinates and provenance for ETA calculations."""

    lat: float
    lng: float
    city: str
    source: CoordinateSource
    address_id: uuid.UUID | None = None


def _validate_coordinates(lat: float, lng: float, label: str = "coordinates") -> None:
    if not (math.isfinite(lat) and math.isfinite(lng)):
        raise ValueError(f"{label} must be finite numbers.")
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"{label} latitude out of bounds [-90, 90]: {lat}")
    if not (-180.0 <= lng <= 180.0):
        raise ValueError(f"{label} longitude out of bounds [-180, 180]: {lng}")


class ETAService:
    """Deterministic ETA calculator and owned delivery-coordinate resolver."""

    @staticmethod
    def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
        """Compute great-circle distance in kilometers between two WGS84 points."""
        _validate_coordinates(lat1, lng1, "origin")
        _validate_coordinates(lat2, lng2, "destination")

        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        delta_phi = math.radians(lat2 - lat1)
        delta_lambda = math.radians(lng2 - lng1)

        sin_dphi = math.sin(delta_phi / 2.0)
        sin_dlambda = math.sin(delta_lambda / 2.0)
        a = sin_dphi * sin_dphi + math.cos(phi1) * math.cos(phi2) * (
            sin_dlambda * sin_dlambda
        )
        # Clamp to [0.0, 1.0] to guard against floating-point overshoot at antipodes.
        a = min(1.0, max(0.0, a))
        return 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))

    @staticmethod
    def calculate_travel_minutes(distance_km: float) -> int:
        """Apply travel_minutes = max(5, round(haversine_km * 2.5) + 3)."""
        if not math.isfinite(distance_km) or distance_km < 0.0:
            raise ValueError(f"distance_km must be a non-negative finite number: {distance_km}")
        return max(
            MIN_TRAVEL_MINUTES,
            round(distance_km * MINUTES_PER_KM) + PICKUP_BUFFER_MINUTES,
        )

    @classmethod
    def calculate_travel_minutes_between(
        cls,
        restaurant_lat: float,
        restaurant_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> int:
        """Compute deterministic travel time between restaurant and delivery destination."""
        distance_km = cls.haversine_km(
            restaurant_lat,
            restaurant_lng,
            dest_lat,
            dest_lng,
        )
        return cls.calculate_travel_minutes(distance_km)

    @classmethod
    def calculate_dish_eta_minutes(
        cls,
        *,
        prep_minutes: int,
        restaurant_lat: float,
        restaurant_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> int:
        """Compute single-dish ETA: prep_minutes + travel_minutes."""
        if prep_minutes <= 0:
            raise ValueError(f"prep_minutes must be positive: {prep_minutes}")
        travel = cls.calculate_travel_minutes_between(
            restaurant_lat=restaurant_lat,
            restaurant_lng=restaurant_lng,
            dest_lat=dest_lat,
            dest_lng=dest_lng,
        )
        return prep_minutes + travel

    @classmethod
    def calculate_cart_eta_minutes(
        cls,
        *,
        prep_minutes_list: Sequence[int],
        restaurant_lat: float,
        restaurant_lng: float,
        dest_lat: float,
        dest_lng: float,
    ) -> int:
        """Compute multi-item cart/order ETA using max(prep_minutes) + travel_minutes."""
        if not prep_minutes_list:
            raise ValueError("prep_minutes_list must contain at least one item.")
        max_prep = max(prep_minutes_list)
        if min(prep_minutes_list) <= 0:
            raise ValueError("All prep_minutes entries must be positive.")
        travel = cls.calculate_travel_minutes_between(
            restaurant_lat=restaurant_lat,
            restaurant_lng=restaurant_lng,
            dest_lat=dest_lat,
            dest_lng=dest_lng,
        )
        return max_prep + travel

    @staticmethod
    def get_city_centroid_destination(city: str) -> DeliveryDestination:
        """Build deterministic city-centroid fallback coordinates from CITY_CENTROIDS."""
        coords = CITY_CENTROIDS.get(city)
        if coords is None:
            raise ValueError(f"No documented city centroid exists for city: {city!r}")
        lat, lng = coords
        return DeliveryDestination(
            lat=lat,
            lng=lng,
            city=city,
            source="city_centroid",
            address_id=None,
        )

    @classmethod
    async def resolve_delivery_destination(
        cls,
        session: AsyncSession,
        user: User,
        *,
        target_city: str,
        delivery_address_id: uuid.UUID | None = None,
    ) -> DeliveryDestination:
        """Resolve server-trusted delivery coordinates for an authenticated user.

        Rules:
        1. If `delivery_address_id` is supplied, verify ownership (`user_id == user.id`);
           missing or cross-user IDs raise 404 RESOURCE_NOT_FOUND to prevent enumeration.
        2. Otherwise, check the user's default saved address (`is_default=True`). If it
           exists and resides in `target_city`, use its exact coordinates.
        3. Otherwise (no saved default address, or browsing a different city without
           selecting an explicit address), fall back deterministically to
           `CITY_CENTROIDS[target_city]`.
        """
        if delivery_address_id is not None:
            address = (
                await session.execute(
                    select(UserAddress).where(
                        UserAddress.id == delivery_address_id,
                        UserAddress.user_id == user.id,
                    )
                )
            ).scalar_one_or_none()
            if address is None:
                raise AppError(
                    code="RESOURCE_NOT_FOUND",
                    message="Delivery address not found.",
                    status_code=status.HTTP_404_NOT_FOUND,
                )
            return DeliveryDestination(
                lat=address.lat,
                lng=address.lng,
                city=address.city,
                source="selected_address",
                address_id=address.id,
            )

        default_address = (
            await session.execute(
                select(UserAddress).where(
                    UserAddress.user_id == user.id,
                    UserAddress.is_default.is_(True),
                )
            )
        ).scalar_one_or_none()

        if default_address is not None and default_address.city == target_city:
            return DeliveryDestination(
                lat=default_address.lat,
                lng=default_address.lng,
                city=default_address.city,
                source="default_address",
                address_id=default_address.id,
            )

        fallback_city = target_city if target_city in CITY_CENTROIDS else user.city
        return cls.get_city_centroid_destination(fallback_city)
