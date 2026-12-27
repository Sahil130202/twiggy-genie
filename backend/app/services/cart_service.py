"""Persistent single-restaurant cart service with row-level locking and safety enforcement.

Locking hierarchy (strictly ordered to prevent deadlocks across concurrent
cart operations and future Phase 3C preview/order-placement transactions):
  1. `users` row (`SELECT ... FOR UPDATE`, `populate_existing=True`) — serializes
     all cart mutations for the authenticated user, prevents duplicate `carts`
     creation races, and reloads the freshest committed profile (`diet`, `allergens`,
     `unsupported_allergens`, `budget_inr`).
  2. `carts` row (`SELECT ... FOR UPDATE`) — locks the user's cart header.
  3. `cart_items` rows (`SELECT ... ORDER BY dish_id ASC FOR UPDATE`) — locks
     existing line items in deterministic key order.
  4. `order_confirmations` (`UPDATE ... WHERE user_id = :uid AND status = 'PENDING'`)
     — atomically invalidates pending checkout confirmations whenever cart contents
     mutate.

All prices and totals are derived strictly from PostgreSQL `dishes.price` using
the transparent demo pricing policy (`delivery_fee_inr = 0`, `tax_inr = 0`,
`grand_total_inr = subtotal_inr`).
"""

from collections.abc import Sequence
from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

from fastapi import status
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.cart import Cart, CartItem
from app.models.catalog import Dish, Restaurant
from app.models.conversation import Conversation
from app.models.order import OrderConfirmation
from app.models.user import User
from app.schemas.cart import (
    MAX_CART_ITEM_QUANTITY,
    CartItemAddRequest,
    CartItemResponse,
    CartItemUpdateRequest,
    CartResponse,
)
from app.services.conversation_context import (
    build_effective_safety_user,
    resolve_conversation_constraints,
)
from app.services.safety_service import SafetyGuardrailService

REASON_RESTAURANT_CLOSED = "RESTAURANT_CLOSED"
REASON_DISH_UNAVAILABLE = "DISH_UNAVAILABLE"
REASON_DIFFERENT_RESTAURANT_IN_CART = "DIFFERENT_RESTAURANT_IN_CART"
REASON_CART_CONTAINS_INCOMPATIBLE_ITEMS = "CART_CONTAINS_INCOMPATIBLE_ITEMS"
REASON_CART_VERSION_CONFLICT = "CART_VERSION_CONFLICT"
REASON_REQUEST_BUDGET_EXCEEDED = "REQUEST_BUDGET_EXCEEDED"
REASON_QUANTITY_LIMIT_EXCEEDED = "QUANTITY_LIMIT_EXCEEDED"

DEMO_DELIVERY_FEE_INR = 0
DEMO_TAX_INR = 0


def _assert_expected_cart_version(
    cart: Cart | None,
    expected_version: int | None,
) -> None:
    """Enforce optional optimistic concurrency check against `Cart.version` (F-16)."""
    if expected_version is None:
        return
    current_version = cart.version if cart is not None else 0
    if current_version != expected_version:
        raise AppError(
            code=REASON_CART_VERSION_CONFLICT,
            message=(
                f"Cart version mismatch (expected {expected_version}, current {current_version}). "
                "Refresh your cart and retry."
            ),
            status_code=status.HTTP_409_CONFLICT,
            details={
                "expected_version": expected_version,
                "current_version": current_version,
            },
        )


async def _lock_and_reload_user(session: AsyncSession, user_id: uuid.UUID) -> User:
    """Acquire exclusive per-user lock and reload freshest committed profile attributes."""
    locked_user = (
        await session.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked_user is None:
        raise AppError(
            code="UNAUTHORIZED",
            message="Invalid or expired authentication token.",
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return locked_user


async def _get_locked_cart(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> Cart | None:
    """Lock and return the user's cart header if it exists."""
    return (
        await session.execute(
            select(Cart)
            .where(Cart.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _get_or_create_locked_cart(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> Cart:
    """Return the locked cart row, creating it safely under the active user row lock."""
    cart = await _get_locked_cart(session, user_id)
    if cart is not None:
        return cart
    cart = Cart(user_id=user_id, restaurant_id=None, version=1)
    session.add(cart)
    await session.flush()
    return cart


async def _get_locked_cart_items(
    session: AsyncSession,
    cart_id: uuid.UUID,
) -> list[CartItem]:
    """Lock all items in a cart in deterministic `dish_id ASC` order."""
    result = await session.execute(
        select(CartItem)
        .where(CartItem.cart_id == cart_id)
        .order_by(CartItem.dish_id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def _invalidate_pending_confirmations(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> int:
    """Transition all PENDING order confirmations owned by user_id to INVALIDATED."""
    result = await session.execute(
        update(OrderConfirmation)
        .where(
            OrderConfirmation.user_id == user_id,
            OrderConfirmation.status == "PENDING",
        )
        .values(status="INVALIDATED")
    )
    return int(result.rowcount or 0)


async def _load_dish_with_restaurant(
    session: AsyncSession,
    dish_id: str,
) -> tuple[Dish, Restaurant]:
    """Load an existing dish and its parent restaurant in one joined query."""
    row = (
        await session.execute(
            select(Dish, Restaurant)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(Dish.id == dish_id)
        )
    ).one_or_none()
    if row is None:
        raise AppError(
            code="RESOURCE_NOT_FOUND",
            message=f"Dish {dish_id} not found.",
            status_code=status.HTTP_404_NOT_FOUND,
            details={"dish_id": dish_id},
        )
    return row[0], row[1]


def _validate_dish_orderable_for_cart(
    user: User,
    dish: Dish,
    restaurant: Restaurant,
) -> None:
    """Enforce restaurant open, dish available, and SafetyGuardrailService checks."""
    if not restaurant.is_open:
        raise AppError(
            code=REASON_RESTAURANT_CLOSED,
            message=f"Restaurant {restaurant.id} ({restaurant.name}) is currently closed.",
            status_code=status.HTTP_409_CONFLICT,
            details={"restaurant_id": restaurant.id, "dish_id": dish.id},
        )
    if not dish.is_available:
        raise AppError(
            code=REASON_DISH_UNAVAILABLE,
            message=f"Dish {dish.id} ({dish.name}) is currently unavailable.",
            status_code=status.HTTP_409_CONFLICT,
            details={"dish_id": dish.id, "restaurant_id": restaurant.id},
        )
    SafetyGuardrailService.assert_dish_safe_for_user(user, dish)


def _enforce_request_max_total(
    prospective_total_inr: int,
    max_total_inr: int | None,
) -> None:
    """Hard-enforce an explicitly supplied request-specific spending cap."""
    if max_total_inr is not None and prospective_total_inr > max_total_inr:
        raise AppError(
            code=REASON_REQUEST_BUDGET_EXCEEDED,
            message=(
                f"Prospective cart total (Rs. {prospective_total_inr}) exceeds "
                f"request budget limit (Rs. {max_total_inr})."
            ),
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            details={
                "prospective_total_inr": prospective_total_inr,
                "max_total_inr": max_total_inr,
                "excess_inr": prospective_total_inr - max_total_inr,
            },
        )


def _build_empty_cart_response(
    user: User,
    *,
    cart: Cart | None,
    high_value_threshold_inr: int,
) -> CartResponse:
    """Construct a consistent empty CartResponse."""
    return CartResponse(
        cart_id=cart.id if cart is not None else None,
        version=cart.version if cart is not None else 0,
        restaurant_id=None,
        restaurant_name=None,
        restaurant_is_open=None,
        items=[],
        item_count=0,
        total_quantity=0,
        subtotal_inr=0,
        delivery_fee_inr=DEMO_DELIVERY_FEE_INR,
        tax_inr=DEMO_TAX_INR,
        grand_total_inr=0,
        all_items_safe=True,
        all_items_available=True,
        profile_budget_inr=user.budget_inr,
        exceeds_profile_budget=False,
        high_value_threshold_inr=high_value_threshold_inr,
        requires_high_value_ack=False,
        updated_at=cart.updated_at if cart is not None else None,
    )


async def _hydrate_cart_response(
    session: AsyncSession,
    user: User,
    cart: Cart | None,
    *,
    high_value_threshold_inr: int,
) -> CartResponse:
    """Hydrate a CartResponse in O(1) queries with live DB prices and live safety checks."""
    if cart is None:
        return _build_empty_cart_response(
            user,
            cart=None,
            high_value_threshold_inr=high_value_threshold_inr,
        )

    rows: Sequence[tuple[CartItem, Dish, Restaurant]] = (
        await session.execute(
            select(CartItem, Dish, Restaurant)
            .join(Dish, CartItem.dish_id == Dish.id)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .where(CartItem.cart_id == cart.id)
            .order_by(CartItem.dish_id.asc())
        )
    ).all()

    if not rows:
        return _build_empty_cart_response(
            user,
            cart=cart,
            high_value_threshold_inr=high_value_threshold_inr,
        )

    restaurant = rows[0][2]
    item_responses: list[CartItemResponse] = []
    subtotal_inr = 0
    total_quantity = 0
    all_items_safe = True
    all_items_available = restaurant.is_open

    for cart_item, dish, item_restaurant in rows:
        assessment = SafetyGuardrailService.assess_dish_for_user(user, dish)
        unit_price = dish.price
        line_total = unit_price * cart_item.quantity
        subtotal_inr += line_total
        total_quantity += cart_item.quantity
        if not assessment.safe_for_user:
            all_items_safe = False
        if not dish.is_available or not item_restaurant.is_open:
            all_items_available = False

        raw_allergens: list[str] | None = (
            None if dish.allergens is None else list(dish.allergens)
        )
        item_responses.append(
            CartItemResponse(
                dish_id=dish.id,
                dish_name=dish.name,
                quantity=cart_item.quantity,
                unit_price_inr=unit_price,
                line_total_inr=line_total,
                veg_type=dish.veg_type,  # type: ignore[arg-type]
                jain_friendly=dish.jain_friendly,
                allergens=raw_allergens,
                is_available=dish.is_available,
                restaurant_is_open=item_restaurant.is_open,
                diet_compatible=assessment.diet_compatible,
                allergen_status=assessment.allergen_status,
                matched_allergens=list(assessment.matched_allergens),
                unsupported_allergens=list(assessment.unsupported_allergens),
                safe_for_user=assessment.safe_for_user,
                reason_code=assessment.reason_code,
            )
        )

    grand_total_inr = subtotal_inr + DEMO_DELIVERY_FEE_INR + DEMO_TAX_INR
    exceeds_profile_budget = (
        user.budget_inr is not None and grand_total_inr > user.budget_inr
    )
    requires_high_value_ack = grand_total_inr > high_value_threshold_inr

    return CartResponse(
        cart_id=cart.id,
        version=cart.version,
        restaurant_id=restaurant.id,
        restaurant_name=restaurant.name,
        restaurant_is_open=restaurant.is_open,
        items=item_responses,
        item_count=len(item_responses),
        total_quantity=total_quantity,
        subtotal_inr=subtotal_inr,
        delivery_fee_inr=DEMO_DELIVERY_FEE_INR,
        tax_inr=DEMO_TAX_INR,
        grand_total_inr=grand_total_inr,
        all_items_safe=all_items_safe,
        all_items_available=all_items_available,
        profile_budget_inr=user.budget_inr,
        exceeds_profile_budget=exceeds_profile_budget,
        high_value_threshold_inr=high_value_threshold_inr,
        requires_high_value_ack=requires_high_value_ack,
        updated_at=cart.updated_at,
    )


async def get_cart(
    session: AsyncSession,
    user: User,
    *,
    conversation_id: uuid.UUID | None = None,
    high_value_threshold_inr: int = 2000,
) -> CartResponse:
    """Read the authenticated user's cart with live DB prices and safety revalidation (O(1) queries)."""
    conv_constraints = await resolve_conversation_constraints(
        session,
        user,
        conversation_id=conversation_id,
    )
    cart = (
        await session.execute(select(Cart).where(Cart.user_id == user.id))
    ).scalar_one_or_none()
    return await _hydrate_cart_response(
        session,
        conv_constraints.effective_user,  # type: ignore[arg-type]
        cart,
        high_value_threshold_inr=high_value_threshold_inr,
    )


async def _resolve_server_conversation_constraints(
    session: AsyncSession,
    user: User,
    *,
    conversation_id: uuid.UUID | None,
    client_max_total_inr: int | None,
) -> tuple[int | None, list[str]]:
    """Resolve authoritative persisted spending cap & unsupported allergens from explicit conversation."""
    resolved = await resolve_conversation_constraints(
        session,
        user,
        conversation_id=conversation_id,
    )
    server_cap = resolved.active_max_total_inr
    conv_unsupported = list(resolved.conversation_unsupported_allergens)

    if server_cap is not None and client_max_total_inr is not None:
        effective_cap: int | None = min(server_cap, client_max_total_inr)
    elif server_cap is not None:
        effective_cap = server_cap
    else:
        effective_cap = client_max_total_inr

    return effective_cap, conv_unsupported


def _validate_dish_orderable_with_conversation_allergens(
    user: User,
    dish: Dish,
    restaurant: Restaurant,
    extra_unsupported_allergens: list[str],
) -> None:
    """Enforce open restaurant, available dish, and SafetyGuardrailService incl. active chat allergens."""
    effective_user = build_effective_safety_user(user, extra_unsupported_allergens)
    _validate_dish_orderable_for_cart(effective_user, dish, restaurant)  # type: ignore[arg-type]


async def add_cart_item(
    session: AsyncSession,
    user: User,
    payload: CartItemAddRequest,
    *,
    high_value_threshold_inr: int = 2000,
) -> CartResponse:
    """Atomically validate and add/increment/replace a dish in the authenticated user's cart."""
    try:
        locked_user = await _lock_and_reload_user(session, user.id)
        effective_max_total_inr, conv_unsupported = (
            await _resolve_server_conversation_constraints(
                session,
                locked_user,
                conversation_id=payload.conversation_id,
                client_max_total_inr=payload.max_total_inr,
            )
        )
        effective_user = build_effective_safety_user(locked_user, conv_unsupported)
        dish, restaurant = await _load_dish_with_restaurant(session, payload.dish_id)

        # Validate restaurant open, dish available, and SafetyGuardrailService BEFORE
        # touching any existing cart rows (failed replace_cart never destroys cart).
        _validate_dish_orderable_with_conversation_allergens(
            locked_user, dish, restaurant, conv_unsupported
        )

        cart = await _get_locked_cart(session, locked_user.id)
        _assert_expected_cart_version(cart, payload.expected_version)
        if cart is None:
            cart = Cart(user_id=locked_user.id, restaurant_id=None, version=1)
            session.add(cart)
            await session.flush()
        existing_items = await _get_locked_cart_items(session, cart.id)

        # Determine single-restaurant compatibility & prospective state.
        if (
            existing_items
            and cart.restaurant_id is not None
            and cart.restaurant_id != restaurant.id
            and not payload.replace_cart
        ):
            raise AppError(
                code=REASON_DIFFERENT_RESTAURANT_IN_CART,
                message=(
                    f"Cart already contains items from restaurant {cart.restaurant_id}. "
                    "Clear cart or pass replace_cart=true to switch restaurants."
                ),
                status_code=status.HTTP_409_CONFLICT,
                details={
                    "current_restaurant_id": cart.restaurant_id,
                    "requested_restaurant_id": restaurant.id,
                },
            )

        if payload.replace_cart:
            prospective_total_inr = dish.price * payload.quantity
            _enforce_request_max_total(prospective_total_inr, effective_max_total_inr)

            # Clear existing items and insert replacement dish atomically.
            if existing_items:
                for old_item in existing_items:
                    await session.delete(old_item)
                await session.flush()

            cart.restaurant_id = restaurant.id
            await session.flush()
            session.add(
                CartItem(
                    cart_id=cart.id,
                    dish_id=dish.id,
                    quantity=payload.quantity,
                )
            )
        else:
            existing_by_dish = {item.dish_id: item for item in existing_items}
            existing_target = existing_by_dish.get(dish.id)

            new_target_qty = (
                existing_target.quantity + payload.quantity
                if existing_target is not None
                else payload.quantity
            )
            if new_target_qty > MAX_CART_ITEM_QUANTITY:
                raise AppError(
                    code=REASON_QUANTITY_LIMIT_EXCEEDED,
                    message=(
                        f"Total quantity ({new_target_qty}) for dish {dish.id} exceeds "
                        f"maximum allowed ({MAX_CART_ITEM_QUANTITY})."
                    ),
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    details={
                        "dish_id": dish.id,
                        "current_quantity": existing_target.quantity if existing_target else 0,
                        "requested_quantity": payload.quantity,
                        "max_quantity": MAX_CART_ITEM_QUANTITY,
                    },
                )

            # Batch-load existing other dishes to enforce F-10 drift guard AND live pricing in 1 query.
            other_dish_ids = [
                item.dish_id for item in existing_items if item.dish_id != dish.id
            ]
            other_prices: dict[str, int] = {}
            if other_dish_ids:
                other_dishes = list(
                    (
                        await session.execute(
                            select(Dish).where(Dish.id.in_(other_dish_ids))
                        )
                    )
                    .scalars()
                    .all()
                )
                incompatible_dish_ids: list[str] = []
                incompatible_reasons: dict[str, str] = {}
                for other_dish in other_dishes:
                    other_prices[other_dish.id] = int(other_dish.price)
                    assessment = SafetyGuardrailService.assess_dish_for_user(
                        effective_user,  # type: ignore[arg-type]
                        other_dish,
                    )
                    if not assessment.safe_for_user:
                        incompatible_dish_ids.append(other_dish.id)
                        incompatible_reasons[other_dish.id] = (
                            assessment.reason_code or "DIET_BLOCKED"
                        )
                    elif not other_dish.is_available:
                        incompatible_dish_ids.append(other_dish.id)
                        incompatible_reasons[other_dish.id] = REASON_DISH_UNAVAILABLE

                if incompatible_dish_ids:
                    incompatible_dish_ids.sort()
                    raise AppError(
                        code=REASON_CART_CONTAINS_INCOMPATIBLE_ITEMS,
                        message=(
                            "Your cart contains items that are no longer compatible with your "
                            "current dietary/allergen profile or availability. Please remove "
                            "incompatible items or clear/replace your cart before adding more items."
                        ),
                        status_code=status.HTTP_409_CONFLICT,
                        details={
                            "incompatible_dish_ids": incompatible_dish_ids,
                            "reasons": incompatible_reasons,
                        },
                    )

            prospective_total_inr = dish.price * new_target_qty + sum(
                other_prices[item.dish_id] * item.quantity
                for item in existing_items
                if item.dish_id != dish.id
            )
            _enforce_request_max_total(prospective_total_inr, effective_max_total_inr)

            if cart.restaurant_id != restaurant.id:
                cart.restaurant_id = restaurant.id
                await session.flush()
            if existing_target is not None:
                existing_target.quantity = new_target_qty
                existing_target.updated_at = datetime.now(timezone.utc)
            else:
                session.add(
                    CartItem(
                        cart_id=cart.id,
                        dish_id=dish.id,
                        quantity=new_target_qty,
                    )
                )

        cart.version += 1
        cart.updated_at = datetime.now(timezone.utc)
        await _invalidate_pending_confirmations(session, locked_user.id)
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return await _hydrate_cart_response(
        session,
        effective_user,  # type: ignore[arg-type]
        cart,
        high_value_threshold_inr=high_value_threshold_inr,
    )


async def update_cart_item_quantity(
    session: AsyncSession,
    user: User,
    dish_id: str,
    payload: CartItemUpdateRequest,
    *,
    high_value_threshold_inr: int = 2000,
) -> CartResponse:
    """Atomically set a cart item's absolute quantity after live safety and budget checks."""
    try:
        locked_user = await _lock_and_reload_user(session, user.id)
        effective_max_total_inr, conv_unsupported = (
            await _resolve_server_conversation_constraints(
                session,
                locked_user,
                conversation_id=payload.conversation_id,
                client_max_total_inr=payload.max_total_inr,
            )
        )
        effective_user = build_effective_safety_user(locked_user, conv_unsupported)
        cart = await _get_locked_cart(session, locked_user.id)
        _assert_expected_cart_version(cart, payload.expected_version)
        if cart is None:
            raise AppError(
                code="RESOURCE_NOT_FOUND",
                message=f"Dish {dish_id} is not in your cart.",
                status_code=status.HTTP_404_NOT_FOUND,
                details={"dish_id": dish_id},
            )

        existing_items = await _get_locked_cart_items(session, cart.id)
        target_item = next((i for i in existing_items if i.dish_id == dish_id), None)
        if target_item is None:
            raise AppError(
                code="RESOURCE_NOT_FOUND",
                message=f"Dish {dish_id} is not in your cart.",
                status_code=status.HTTP_404_NOT_FOUND,
                details={"dish_id": dish_id},
            )

        # Batch-load all dishes in the cart plus the restaurant in 1 joined query.
        all_dish_ids = [item.dish_id for item in existing_items]
        dish_rows = (
            await session.execute(
                select(Dish, Restaurant)
                .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                .where(Dish.id.in_(all_dish_ids))
            )
        ).all()
        dish_map = {d.id: (d, r) for d, r in dish_rows}
        target_dish, target_restaurant = dish_map[dish_id]

        # Revalidate live availability, open status, and SafetyGuardrailService.
        _validate_dish_orderable_with_conversation_allergens(
            locked_user, target_dish, target_restaurant, conv_unsupported
        )

        prospective_total_inr = sum(
            dish_map[item.dish_id][0].price
            * (payload.quantity if item.dish_id == dish_id else item.quantity)
            for item in existing_items
        )
        _enforce_request_max_total(prospective_total_inr, effective_max_total_inr)

        target_item.quantity = payload.quantity
        target_item.updated_at = datetime.now(timezone.utc)
        cart.version += 1
        cart.updated_at = datetime.now(timezone.utc)
        await _invalidate_pending_confirmations(session, locked_user.id)
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return await _hydrate_cart_response(
        session,
        effective_user,  # type: ignore[arg-type]
        cart,
        high_value_threshold_inr=high_value_threshold_inr,
    )


async def remove_incompatible_cart_items(
    session: AsyncSession,
    user: User,
    *,
    conversation_id: uuid.UUID | None = None,
    expected_version: int | None = None,
    high_value_threshold_inr: int = 2000,
) -> CartResponse:
    """Atomically remove all cart items that fail live safety or availability checks (F-10).

    Preserves safe, available items; clears `cart.restaurant_id` if emptied;
    increments `cart.version` and invalidates `PENDING` confirmations whenever
    at least one item is removed.
    """
    user_id = user.id
    needs_cart_reload = False
    try:
        locked_user = await _lock_and_reload_user(session, user_id)
        resolved = await resolve_conversation_constraints(
            session,
            locked_user,
            conversation_id=conversation_id,
        )
        # Snapshot plain safety user view so a no-op rollback never expires attributes.
        effective_user = SimpleNamespace(
            id=locked_user.id,
            diet=locked_user.diet,
            allergens=list(locked_user.allergens or []),
            unsupported_allergens=list(resolved.effective_unsupported_allergens),
            city=locked_user.city,
            budget_inr=locked_user.budget_inr,
            max_spice_level=locked_user.max_spice_level,
        )
        cart = await _get_locked_cart(session, user_id)
        _assert_expected_cart_version(cart, expected_version)

        if cart is not None:
            existing_items = await _get_locked_cart_items(session, cart.id)
            if existing_items:
                dish_ids = [item.dish_id for item in existing_items]
                dish_rows = (
                    await session.execute(
                        select(Dish, Restaurant)
                        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                        .where(Dish.id.in_(dish_ids))
                    )
                ).all()
                dish_map = {d.id: (d, r) for d, r in dish_rows}

                removed_any = False
                remaining_count = 0
                for item in existing_items:
                    pair = dish_map.get(item.dish_id)
                    if pair is None:
                        await session.delete(item)
                        removed_any = True
                        continue
                    dish, rest = pair
                    assessment = SafetyGuardrailService.assess_dish_for_user(
                        effective_user,  # type: ignore[arg-type]
                        dish,
                    )
                    if (
                        not assessment.safe_for_user
                        or not dish.is_available
                        or not rest.is_open
                    ):
                        await session.delete(item)
                        removed_any = True
                    else:
                        remaining_count += 1

                if removed_any:
                    await session.flush()
                    if remaining_count == 0:
                        cart.restaurant_id = None
                    cart.version += 1
                    cart.updated_at = datetime.now(timezone.utc)
                    await _invalidate_pending_confirmations(session, user_id)
                    await session.commit()
                else:
                    await session.rollback()
                    needs_cart_reload = True
            else:
                await session.rollback()
                needs_cart_reload = True
        else:
            await session.rollback()
            needs_cart_reload = True
    except Exception:
        await session.rollback()
        raise

    if needs_cart_reload:
        cart = (
            await session.execute(select(Cart).where(Cart.user_id == user_id))
        ).scalar_one_or_none()

    return await _hydrate_cart_response(
        session,
        effective_user,  # type: ignore[arg-type]
        cart,
        high_value_threshold_inr=high_value_threshold_inr,
    )


async def remove_cart_item(
    session: AsyncSession,
    user: User,
    dish_id: str,
    *,
    expected_version: int | None = None,
    high_value_threshold_inr: int = 2000,
) -> CartResponse:
    """Remove a single dish from the authenticated user's cart and invalidate confirmations."""
    try:
        locked_user = await _lock_and_reload_user(session, user.id)
        cart = await _get_locked_cart(session, locked_user.id)
        _assert_expected_cart_version(cart, expected_version)
        if cart is None:
            raise AppError(
                code="RESOURCE_NOT_FOUND",
                message=f"Dish {dish_id} is not in your cart.",
                status_code=status.HTTP_404_NOT_FOUND,
                details={"dish_id": dish_id},
            )

        existing_items = await _get_locked_cart_items(session, cart.id)
        target_item = next((i for i in existing_items if i.dish_id == dish_id), None)
        if target_item is None:
            raise AppError(
                code="RESOURCE_NOT_FOUND",
                message=f"Dish {dish_id} is not in your cart.",
                status_code=status.HTTP_404_NOT_FOUND,
                details={"dish_id": dish_id},
            )

        await session.delete(target_item)
        await session.flush()
        if len(existing_items) == 1:
            cart.restaurant_id = None
        cart.version += 1
        cart.updated_at = datetime.now(timezone.utc)
        await _invalidate_pending_confirmations(session, locked_user.id)
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return await _hydrate_cart_response(
        session,
        locked_user,
        cart,
        high_value_threshold_inr=high_value_threshold_inr,
    )


async def clear_cart(
    session: AsyncSession,
    user: User,
    *,
    expected_version: int | None = None,
    high_value_threshold_inr: int = 2000,
) -> CartResponse:
    """Clear all items from the authenticated user's cart and invalidate confirmations."""
    try:
        locked_user = await _lock_and_reload_user(session, user.id)
        cart = await _get_locked_cart(session, locked_user.id)
        _assert_expected_cart_version(cart, expected_version)
        if cart is not None:
            await session.execute(
                delete(CartItem)
                .where(CartItem.cart_id == cart.id)
                .execution_options(synchronize_session=False)
            )
            cart.restaurant_id = None
            cart.version += 1
            cart.updated_at = datetime.now(timezone.utc)
        await _invalidate_pending_confirmations(session, locked_user.id)
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return await _hydrate_cart_response(
        session,
        locked_user,
        cart,
        high_value_threshold_inr=high_value_threshold_inr,
    )
