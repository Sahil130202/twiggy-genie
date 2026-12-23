"""Canonical domain constants, city centroids, and allergen/email normalizers."""

from collections.abc import Sequence
import re

SUPPORTED_DIETS: tuple[str, ...] = ("veg", "jain", "eggetarian", "nonveg")
SUPPORTED_DIETS_SET: frozenset[str] = frozenset(SUPPORTED_DIETS)

# Seven canonical dataset allergen tags (no ingredients column exists in dataset).
SUPPORTED_ALLERGENS: tuple[str, ...] = (
    "dairy",
    "egg",
    "gluten",
    "peanut",
    "shellfish",
    "soy",
    "tree_nut",
)
SUPPORTED_ALLERGENS_SET: frozenset[str] = frozenset(SUPPORTED_ALLERGENS)

# Deterministic city centroids computed from data/twiggy_genie_v1/restaurants.json
# and documented verbatim in DATASET_REPORT.md.
CITY_CENTROIDS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.96801, 77.58710),
    "Chennai": (13.06893, 80.27467),
    "Delhi": (28.62248, 77.21457),
    "Hyderabad": (17.38923, 78.48036),
    "Mumbai": (19.05897, 72.87822),
    "Pune": (18.51159, 73.87447),
}
SUPPORTED_CITIES: tuple[str, ...] = tuple(CITY_CENTROIDS.keys())
_CITY_LOOKUP: dict[str, str] = {city.lower(): city for city in SUPPORTED_CITIES}

_SEPARATOR_RE = re.compile(r"[\s\-]+")
_ALLOWED_ALLERGEN_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def normalize_email(email: str) -> str:
    """Normalize email addresses consistently for lookup and storage."""
    return email.strip().lower()


def normalize_city(city: str) -> str:
    """Validate and return canonical casing for one of the six dataset cities."""
    cleaned = city.strip()
    canonical = _CITY_LOOKUP.get(cleaned.lower())
    if canonical is None:
        supported = ", ".join(SUPPORTED_CITIES)
        raise ValueError(f"Unsupported city. Must be one of: {supported}.")
    return canonical


def normalize_allergen_tag(raw_tag: str) -> str:
    """Normalize a single allergen tag to lowercase underscore-separated form."""
    cleaned = _SEPARATOR_RE.sub("_", raw_tag.strip().lower()).strip("_")
    if not cleaned:
        raise ValueError("Allergen tag must not be blank.")
    if not _ALLOWED_ALLERGEN_RE.match(cleaned):
        raise ValueError(
            "Allergen tag must be 1-64 alphanumeric/underscore characters."
        )
    return cleaned


def partition_allergens(raw_allergens: Sequence[str]) -> tuple[list[str], list[str]]:
    """Normalize, deduplicate, and split allergens into (supported, unsupported).

    Unrecognized allergens are never silently dropped; they are retained in
    unsupported_allergens for fail-closed handling in M2/M5.
    """
    supported: set[str] = set()
    unsupported: set[str] = set()
    for raw in raw_allergens:
        tag = normalize_allergen_tag(raw)
        if tag in SUPPORTED_ALLERGENS_SET:
            supported.add(tag)
        else:
            unsupported.add(tag)
    return sorted(supported), sorted(unsupported)
