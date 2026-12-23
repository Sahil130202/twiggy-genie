"""Unit tests for deterministic ETAService and Bengaluru Intent #1 reference benchmarks."""

import json
import math

import pytest

from app.core.constants import CITY_CENTROIDS
from app.services.eta_service import ETAService
from tests.conftest import DATASET_DIR


def test_haversine_known_coordinates_and_edge_cases() -> None:
    # Identical coordinates -> exact 0 km.
    assert ETAService.haversine_km(12.96801, 77.58710, 12.96801, 77.58710) == 0.0

    # 1 degree of latitude along a meridian is ~111.195 km for R=6371.0 km.
    one_deg_lat = ETAService.haversine_km(0.0, 77.0, 1.0, 77.0)
    assert math.isclose(one_deg_lat, 111.1949266, rel_tol=1e-5)

    # Known pair: Bengaluru centroid to Mumbai centroid (~840 km great-circle).
    blat, blng = CITY_CENTROIDS["Bengaluru"]
    mlat, mlng = CITY_CENTROIDS["Mumbai"]
    blr_bom_km = ETAService.haversine_km(blat, blng, mlat, mlng)
    assert 835.0 <= blr_bom_km <= 850.0

    # Antipodal points must clamp cleanly without math domain error (~pi * R).
    antipodal_km = ETAService.haversine_km(0.0, 0.0, 0.0, 180.0)
    assert math.isclose(antipodal_km, math.pi * 6371.0, rel_tol=1e-6)


@pytest.mark.parametrize(
    ("distance_km", "expected_travel_minutes"),
    [
        # Floor of 5 minutes applies for short distances
        (0.0, 5),
        (0.4, 5),
        (0.8, 5),   # 0.8 * 2.5 = 2.0 -> 2 + 3 = 5
        (1.0, 5),   # 1.0 * 2.5 = 2.5 -> round(2.5)=2 -> 2 + 3 = 5
        # Rounding boundaries
        (1.01, 6),  # 2.525 -> round=3 -> 6
        (1.2, 6),   # 3.0 -> 6
        (1.4, 7),   # 3.5 -> round(3.5)=4 -> 7
        (1.8, 7),   # 4.5 -> round(4.5)=4 -> 7
        (2.0, 8),   # 5.0 -> 8
        (2.2, 9),   # 5.5 -> round(5.5)=6 -> 9
        (4.0, 13),  # 10.0 -> 13
    ],
)
def test_travel_minutes_minimum_floor_and_rounding_boundaries(
    distance_km: float,
    expected_travel_minutes: int,
) -> None:
    assert ETAService.calculate_travel_minutes(distance_km) == expected_travel_minutes


@pytest.mark.parametrize("prep_minutes", [10, 12, 15, 18, 20, 25, 30])
def test_dish_eta_varies_linearly_with_prep_minutes(prep_minutes: int) -> None:
    # Same-point distance -> minimum 5 min travel time
    eta = ETAService.calculate_dish_eta_minutes(
        prep_minutes=prep_minutes,
        restaurant_lat=12.96801,
        restaurant_lng=77.58710,
        dest_lat=12.96801,
        dest_lng=77.58710,
    )
    assert eta == prep_minutes + 5


def test_cart_eta_uses_maximum_prep_minutes() -> None:
    cart_eta = ETAService.calculate_cart_eta_minutes(
        prep_minutes_list=[10, 25, 15],
        restaurant_lat=12.96801,
        restaurant_lng=77.58710,
        dest_lat=12.96801,
        dest_lng=77.58710,
    )
    assert cart_eta == 25 + 5

    with pytest.raises(ValueError):
        ETAService.calculate_cart_eta_minutes(
            prep_minutes_list=[],
            restaurant_lat=12.96801,
            restaurant_lng=77.58710,
            dest_lat=12.96801,
            dest_lng=77.58710,
        )


def test_city_centroid_fallback_uses_authoritative_mapping() -> None:
    for city, (expected_lat, expected_lng) in CITY_CENTROIDS.items():
        dest = ETAService.get_city_centroid_destination(city)
        assert dest.city == city
        assert dest.lat == expected_lat
        assert dest.lng == expected_lng
        assert dest.source == "city_centroid"
        assert dest.address_id is None

    with pytest.raises(ValueError):
        ETAService.get_city_centroid_destination("Atlantis")


def test_invalid_inputs_rejected() -> None:
    with pytest.raises(ValueError):
        ETAService.haversine_km(95.0, 77.0, 12.0, 77.0)
    with pytest.raises(ValueError):
        ETAService.haversine_km(12.0, 190.0, 12.0, 77.0)
    with pytest.raises(ValueError):
        ETAService.haversine_km(float("nan"), 77.0, 12.0, 77.0)
    with pytest.raises(ValueError):
        ETAService.calculate_travel_minutes(-1.0)
    with pytest.raises(ValueError):
        ETAService.calculate_dish_eta_minutes(
            prep_minutes=0,
            restaurant_lat=12.96801,
            restaurant_lng=77.58710,
            dest_lat=12.96801,
            dest_lng=77.58710,
        )


@pytest.mark.parametrize(
    ("dish_id", "expected_restaurant_id", "expected_eta_minutes"),
    [
        ("D2114", "R085", 20),
        ("D2421", "R097", 24),
        ("D2707", "R109", 25),
    ],
)
def test_bengaluru_intent_1_reference_eta_benchmarks(
    dish_id: str,
    expected_restaurant_id: str,
    expected_eta_minutes: int,
) -> None:
    """Verify exact documented Bengaluru Intent #1 ETA benchmarks against source dataset."""
    restaurants = {
        r["id"]: r
        for r in json.loads((DATASET_DIR / "restaurants.json").read_text(encoding="utf-8"))
    }
    dishes = {
        d["id"]: d
        for d in json.loads((DATASET_DIR / "dishes.json").read_text(encoding="utf-8"))
    }

    dish = dishes[dish_id]
    assert dish["restaurant_id"] == expected_restaurant_id
    restaurant = restaurants[expected_restaurant_id]
    dest = ETAService.get_city_centroid_destination("Bengaluru")

    eta = ETAService.calculate_dish_eta_minutes(
        prep_minutes=dish["prep_minutes"],
        restaurant_lat=restaurant["lat"],
        restaurant_lng=restaurant["lng"],
        dest_lat=dest.lat,
        dest_lng=dest.lng,
    )
    assert eta == expected_eta_minutes
