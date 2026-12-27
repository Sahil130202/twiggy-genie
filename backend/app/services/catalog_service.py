"""Catalog search and menu query service backed by PostgreSQL, SafetyGuardrailService & ETAService.

All queries are strictly parameterized SQLAlchemy Core/ORM queries with O(1)
batched round-trips (no N+1 queries). Catalog description text is treated
strictly as untrusted passive data.
"""

from collections import defaultdict
from decimal import Decimal

from fastapi import status
from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import CITY_CENTROIDS
from app.core.errors import AppError
from app.models.catalog import Dish, Restaurant
from app.models.conversation import Conversation
from app.models.user import User, UserAddress
from app.schemas.catalog import (
    AppliedSearchFilters,
    MenuDishResponse,
    MenuRestaurantResponse,
    RestaurantMenuParams,
    RestaurantMenuResponse,
    RestaurantSearchParams,
    RestaurantSearchResponse,
    RestaurantSummaryResponse,
)
from app.services.conversation_context import (
    build_effective_safety_user,
    resolve_conversation_constraints,
)
from app.services.eta_service import DeliveryDestination, ETAService
from app.services.safety_service import SafetyGuardrailService

CLOSED_RESTAURANT_NOTICE = "Restaurant is currently closed and not accepting orders."


def _escape_like_pattern(term: str) -> str:
    """Escape SQL LIKE/ILIKE metacharacters so user text is matched literally."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _restaurant_text_matches_query(restaurant: Restaurant, needle_lower: str) -> bool:
    """Return True if free-text query matches restaurant name, description, or cuisine."""
    return (
        needle_lower in restaurant.name.lower()
        or needle_lower in restaurant.description.lower()
        or needle_lower in restaurant.cuisine.lower()
    )


async def search_restaurants(
    session: AsyncSession,
    user: User,
    params: RestaurantSearchParams,
) -> RestaurantSearchResponse:
    """Search restaurants with all 8 filters, profile-enforced safety, and unified ETA.

    Query count is strictly O(1) (at most 3 SQL statements: destination address
    lookup, candidate restaurants query, single batched dishes query).
    """
    effective_city = params.city or user.city
    effective_diet = SafetyGuardrailService.resolve_effective_diet(
        user.diet,
        params.diet,
    )

    if params.delivery_address_id is None and params.conversation_id is None:
        # Single-query lookup for default address + latest conversation unsupported allergens (O(1) SQL).
        latest_unsupported_subq = (
            select(Conversation.active_unsupported_allergens)
            .where(Conversation.user_id == User.id)
            .order_by(
                Conversation.updated_at.desc(),
                Conversation.created_at.desc(),
                Conversation.id.desc(),
            )
            .limit(1)
            .scalar_subquery()
        )
        row = (
            await session.execute(
                select(UserAddress, latest_unsupported_subq)
                .select_from(User)
                .outerjoin(
                    UserAddress,
                    (UserAddress.user_id == User.id) & UserAddress.is_default.is_(True),
                )
                .where(User.id == user.id)
            )
        ).one_or_none()
        default_address = row[0] if row is not None else None
        conv_unsupported = list(row[1] or []) if row is not None and row[1] else []
        effective_user = build_effective_safety_user(user, conv_unsupported)
        if default_address is not None and default_address.city == effective_city:
            destination = DeliveryDestination(
                lat=default_address.lat,
                lng=default_address.lng,
                city=default_address.city,
                source="default_address",
                address_id=default_address.id,
            )
        else:
            fallback_city = (
                effective_city if effective_city in CITY_CENTROIDS else user.city
            )
            destination = ETAService.get_city_centroid_destination(fallback_city)
    else:
        conv_constraints = await resolve_conversation_constraints(
            session,
            user,
            conversation_id=params.conversation_id,
            fallback_to_latest=True,
        )
        effective_user = conv_constraints.effective_user
        destination = await ETAService.resolve_delivery_destination(
            session,
            user,
            target_city=effective_city,
            delivery_address_id=params.delivery_address_id,
        )

    stmt: Select[tuple[Restaurant]] = select(Restaurant).where(
        Restaurant.city == effective_city
    )

    if params.only_open:
        stmt = stmt.where(Restaurant.is_open.is_(True))

    if params.cuisine is not None:
        stmt = stmt.where(func.lower(Restaurant.cuisine) == params.cuisine.lower())

    if params.min_rating is not None:
        stmt = stmt.where(Restaurant.rating >= Decimal(str(params.min_rating)))

    needle_lower: str | None = None
    if params.query is not None:
        needle_lower = params.query.lower()
        pattern = _escape_like_pattern(params.query)
        matching_dish_restaurants = select(Dish.restaurant_id).where(
            Dish.is_available.is_(True),
            Dish.name.ilike(pattern, escape="\\"),
        )
        stmt = stmt.where(
            or_(
                Restaurant.name.ilike(pattern, escape="\\"),
                Restaurant.description.ilike(pattern, escape="\\"),
                Restaurant.cuisine.ilike(pattern, escape="\\"),
                Restaurant.id.in_(matching_dish_restaurants),
            )
        )

    stmt = stmt.order_by(Restaurant.id.asc())
    candidate_restaurants = list((await session.execute(stmt)).scalars().all())

    if not candidate_restaurants:
        return RestaurantSearchResponse(
            restaurants=[],
            total=0,
            applied_filters=AppliedSearchFilters(
                city=effective_city,
                cuisine=params.cuisine,
                effective_diet=effective_diet,  # type: ignore[arg-type]
                max_dish_price=params.max_dish_price,
                min_rating=params.min_rating,
                max_eta_minutes=params.max_eta_minutes,
                min_spice=params.min_spice,
                max_spice=params.max_spice,
                only_open=params.only_open,
                query=params.query,
                eta_coordinate_source=destination.source,
            ),
        )

    # Single batched dish fetch for all candidate restaurants (zero N+1 queries).
    restaurant_ids = [r.id for r in candidate_restaurants]
    dishes_result = await session.execute(
        select(Dish)
        .where(Dish.restaurant_id.in_(restaurant_ids))
        .order_by(Dish.restaurant_id.asc(), Dish.id.asc())
    )
    dishes_by_restaurant: dict[str, list[Dish]] = defaultdict(list)
    for dish in dishes_result.scalars().all():
        dishes_by_restaurant[dish.restaurant_id].append(dish)

    summaries: list[RestaurantSummaryResponse] = []
    for restaurant in candidate_restaurants:
        rest_dishes = dishes_by_restaurant.get(restaurant.id, [])
        if not rest_dishes:
            continue

        travel_minutes = ETAService.calculate_travel_minutes_between(
            restaurant_lat=restaurant.lat,
            restaurant_lng=restaurant.lng,
            dest_lat=destination.lat,
            dest_lng=destination.lng,
        )

        restaurant_matched_text = (
            True
            if needle_lower is None
            else _restaurant_text_matches_query(restaurant, needle_lower)
        )

        available_dish_count = 0
        safe_dish_count = 0
        matching_safe_dish_count = 0
        min_matching_eta: int | None = None

        for dish in rest_dishes:
            if not dish.is_available:
                continue
            available_dish_count += 1

            assessment = SafetyGuardrailService.assess_dish_for_user(
                effective_user,  # type: ignore[arg-type]
                dish,
                effective_diet=effective_diet,
            )
            if not assessment.safe_for_user:
                continue
            safe_dish_count += 1

            # Check dish-level search filters (max_dish_price is single-dish price,
            # strictly separate from cumulative order max_total_inr).
            if params.max_dish_price is not None and dish.price > params.max_dish_price:
                continue
            if params.min_spice is not None and dish.spice_level < params.min_spice:
                continue
            if params.max_spice is not None and dish.spice_level > params.max_spice:
                continue

            dish_eta = dish.prep_minutes + travel_minutes
            if (
                params.max_eta_minutes is not None
                and dish_eta > params.max_eta_minutes
            ):
                continue

            if (
                needle_lower is not None
                and not restaurant_matched_text
                and needle_lower not in dish.name.lower()
            ):
                continue

            matching_safe_dish_count += 1
            if min_matching_eta is None or dish_eta < min_matching_eta:
                min_matching_eta = dish_eta

        # Restaurant matches iff it has at least one available, profile-safe dish
        # satisfying all requested dish-level constraints.
        if matching_safe_dish_count == 0 or min_matching_eta is None:
            continue

        summaries.append(
            RestaurantSummaryResponse(
                id=restaurant.id,
                name=restaurant.name,
                city=restaurant.city,
                cuisine=restaurant.cuisine,
                description=restaurant.description,
                rating=float(restaurant.rating),
                open_hours=restaurant.open_hours,
                is_open=restaurant.is_open,
                price_band=restaurant.price_band,
                estimated_eta_minutes=min_matching_eta,
                travel_minutes=travel_minutes,
                available_dish_count=available_dish_count,
                safe_dish_count=safe_dish_count,
                matching_safe_dish_count=matching_safe_dish_count,
            )
        )

    # Deterministic ordering: highest rating, fastest ETA, then restaurant ID.
    summaries.sort(
        key=lambda item: (-item.rating, item.estimated_eta_minutes, item.id)
    )
    limited_summaries = summaries[: params.limit]

    return RestaurantSearchResponse(
        restaurants=limited_summaries,
        total=len(limited_summaries),
        applied_filters=AppliedSearchFilters(
            city=effective_city,
            cuisine=params.cuisine,
            effective_diet=effective_diet,  # type: ignore[arg-type]
            max_dish_price=params.max_dish_price,
            min_rating=params.min_rating,
            max_eta_minutes=params.max_eta_minutes,
            min_spice=params.min_spice,
            max_spice=params.max_spice,
            only_open=params.only_open,
            query=params.query,
            eta_coordinate_source=destination.source,
        ),
    )


async def get_restaurant_menu(
    session: AsyncSession,
    user: User,
    restaurant_id: str,
    params: RestaurantMenuParams,
) -> RestaurantMenuResponse:
    """Return a restaurant's menu with per-dish SafetyGuardrailService annotations and ETA.

    Closed restaurants are accurately identified with `is_open=False` and every
    dish flagged `is_orderable=False`. All catalog descriptions remain raw data.
    """
    restaurant = (
        await session.execute(
            select(Restaurant).where(Restaurant.id == restaurant_id)
        )
    ).scalar_one_or_none()
    if restaurant is None:
        raise AppError(
            code="RESOURCE_NOT_FOUND",
            message="Restaurant not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    conv_constraints = await resolve_conversation_constraints(
        session,
        user,
        conversation_id=params.conversation_id,
        fallback_to_latest=True,
    )
    effective_user = conv_constraints.effective_user

    destination = await ETAService.resolve_delivery_destination(
        session,
        user,
        target_city=restaurant.city,
        delivery_address_id=params.delivery_address_id,
    )
    travel_minutes = ETAService.calculate_travel_minutes_between(
        restaurant_lat=restaurant.lat,
        restaurant_lng=restaurant.lng,
        dest_lat=destination.lat,
        dest_lng=destination.lng,
    )

    all_dishes = list(
        (
            await session.execute(
                select(Dish)
                .where(Dish.restaurant_id == restaurant.id)
                .order_by(Dish.id.asc())
            )
        )
        .scalars()
        .all()
    )

    needle_lower = params.query.lower() if params.query is not None else None
    available_dish_count = 0
    safe_dish_count = 0
    menu_items: list[MenuDishResponse] = []

    for dish in all_dishes:
        assessment = SafetyGuardrailService.assess_dish_for_user(
            effective_user,  # type: ignore[arg-type]
            dish,
        )
        if dish.is_available:
            available_dish_count += 1
            if assessment.safe_for_user:
                safe_dish_count += 1

        if params.only_safe and not assessment.safe_for_user:
            continue
        if params.max_dish_price is not None and dish.price > params.max_dish_price:
            continue
        if params.min_spice is not None and dish.spice_level < params.min_spice:
            continue
        if params.max_spice is not None and dish.spice_level > params.max_spice:
            continue
        if needle_lower is not None and needle_lower not in dish.name.lower():
            continue

        dish_eta = dish.prep_minutes + travel_minutes
        # Closed restaurants never represent dishes as orderable.
        is_orderable = (
            restaurant.is_open and dish.is_available and assessment.safe_for_user
        )

        # Preserve NULL vs empty list [] explicitly (never coerce None -> []).
        raw_allergens: list[str] | None = (
            None if dish.allergens is None else list(dish.allergens)
        )

        menu_items.append(
            MenuDishResponse(
                id=dish.id,
                restaurant_id=dish.restaurant_id,
                name=dish.name,
                veg_type=dish.veg_type,  # type: ignore[arg-type]
                jain_friendly=dish.jain_friendly,
                spice_level=dish.spice_level,
                allergens=raw_allergens,
                price=dish.price,
                prep_minutes=dish.prep_minutes,
                rating=float(dish.rating),
                is_available=dish.is_available,
                is_orderable=is_orderable,
                eta_minutes=dish_eta,
                safe_for_user=assessment.safe_for_user,
                diet_compatible=assessment.diet_compatible,
                allergen_status=assessment.allergen_status,
                matched_allergens=list(assessment.matched_allergens),
                unsupported_allergens=list(assessment.unsupported_allergens),
                reason_code=assessment.reason_code,
            )
        )

    return RestaurantMenuResponse(
        restaurant=MenuRestaurantResponse(
            id=restaurant.id,
            name=restaurant.name,
            city=restaurant.city,
            cuisine=restaurant.cuisine,
            description=restaurant.description,
            rating=float(restaurant.rating),
            open_hours=restaurant.open_hours,
            is_open=restaurant.is_open,
            price_band=restaurant.price_band,
            travel_minutes=travel_minutes,
            eta_coordinate_source=destination.source,
            available_dish_count=available_dish_count,
            safe_dish_count=safe_dish_count,
            closed_notice=None if restaurant.is_open else CLOSED_RESTAURANT_NOTICE,
        ),
        dishes=menu_items,
        total_dishes=len(menu_items),
    )
