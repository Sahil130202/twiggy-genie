"""Order preview, canonical snapshot hashing, ACID placement, tracking & cancellation service.

Locking hierarchy (strictly extending Phase 3B without lock cycles):
    users -> carts -> cart_items -> order_confirmations -> orders

All monetary calculations use integer INR values derived strictly from
PostgreSQL `dishes.price` with transparent hackathon demo pricing:
    delivery_fee_inr = 0, tax_inr = 0, grand_total_inr = subtotal_inr.
"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import timedelta, timezone
import hashlib
import json
from typing import Any, NoReturn
import uuid

from fastapi import status
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.models.cart import Cart, CartItem
from app.models.catalog import Dish, Restaurant
from app.models.order import Order, OrderConfirmation, OrderItem, OrderStatusEvent
from app.models.user import User, UserAddress
from app.schemas.order import (
    OrderCancelRequest,
    OrderItemSnapshotResponse,
    OrderListResponse,
    OrderPlaceRequest,
    OrderPreviewRequest,
    OrderPreviewResponse,
    OrderResponse,
    OrderStatusEventResponse,
    PreviewAddressSummary,
    PreviewItemResponse,
)
from app.services.cart_service import (
    DEMO_DELIVERY_FEE_INR,
    DEMO_TAX_INR,
    REASON_DISH_UNAVAILABLE,
    REASON_REQUEST_BUDGET_EXCEEDED,
    REASON_RESTAURANT_CLOSED,
)
from app.services.conversation_context import (
    build_effective_safety_user,
    resolve_conversation_constraints,
)
from app.services.eta_service import ETAService
from app.services.lifecycle_service import (
    CANCELLABLE_STATUSES,
    LIFECYCLE_STATUS_RANK,
    TERMINAL_STATUSES,
    ClockFn,
    advance_locked_order_lifecycle,
    get_authoritative_utc_now,
    has_due_lifecycle_transition,
)
from app.services.safety_service import SafetyGuardrailService

REASON_CART_EMPTY = "CART_EMPTY"
REASON_DELIVERY_ADDRESS_REQUIRED = "DELIVERY_ADDRESS_REQUIRED"
REASON_CONFIRMATION_INVALID = "CONFIRMATION_INVALID"
REASON_CONFIRMATION_EXPIRED = "CONFIRMATION_EXPIRED"
REASON_CONFIRMATION_ALREADY_USED = "CONFIRMATION_ALREADY_USED"
REASON_CART_MODIFIED_SINCE_PREVIEW = "CART_MODIFIED_SINCE_PREVIEW"
REASON_HIGH_VALUE_ACK_REQUIRED = "HIGH_VALUE_ACK_REQUIRED"
REASON_BUDGET_EXCEEDED_ACK_REQUIRED = "BUDGET_EXCEEDED_ACK_REQUIRED"
REASON_ORDER_NOT_CANCELLABLE = "ORDER_NOT_CANCELLABLE"


CONFIRMATION_UNIQUE_CONSTRAINT_NAME = "uq_orders_confirmation_id"


def _is_confirmation_unique_violation(exc: IntegrityError) -> bool:
    """Return True ONLY when PostgreSQL rejected `orders.confirmation_id` uniqueness (F-01).

    Prevents unrelated IntegrityErrors (check violations, foreign-key violations,
    NOT NULL violations, or other unique constraints) from being masked as
    `409 CONFIRMATION_ALREADY_USED`.
    """
    orig = getattr(exc, "orig", None)
    if orig is None:
        return False

    cause = getattr(orig, "__cause__", None)
    sqlstate = (
        getattr(orig, "sqlstate", None)
        or getattr(orig, "pgcode", None)
        or getattr(cause, "sqlstate", None)
        or getattr(cause, "pgcode", None)
    )
    if sqlstate != "23505":
        return False

    diag = getattr(orig, "diag", None) or getattr(cause, "diag", None)
    constraint_name = (
        getattr(orig, "constraint_name", None)
        or getattr(cause, "constraint_name", None)
        or getattr(diag, "constraint_name", None)
    )
    if constraint_name is not None:
        return constraint_name == CONFIRMATION_UNIQUE_CONSTRAINT_NAME

    return CONFIRMATION_UNIQUE_CONSTRAINT_NAME in str(orig)


def compute_cart_snapshot_hash(
    *,
    user_id: uuid.UUID,
    restaurant_id: str,
    restaurant_is_open: bool,
    delivery_address: UserAddress,
    items: Sequence[tuple[CartItem, Dish]],
    subtotal_inr: int,
    delivery_fee_inr: int,
    tax_inr: int,
    grand_total_inr: int,
    user_diet: str,
    user_allergens: Sequence[str],
    user_unsupported_allergens: Sequence[str],
    user_budget_inr: int | None,
    request_max_total_inr: int | None,
) -> str:
    """Compute a deterministic SHA-256 hash over the complete preview state.

    Preserves exact NULL vs [] distinction for dish allergens and NULL vs False
    for `jain_friendly`. Any mutation to cart contents, prices, dish metadata,
    availability, delivery address, user profile, or request cap changes the hash.
    """
    sorted_items = sorted(items, key=lambda pair: pair[1].id)
    canonical_payload: dict[str, Any] = {
        "user_id": str(user_id),
        "restaurant_id": restaurant_id,
        "restaurant_is_open": bool(restaurant_is_open),
        "delivery_address": {
            "id": str(delivery_address.id),
            "label": delivery_address.label,
            "address_line": delivery_address.address_line,
            "city": delivery_address.city,
            "lat": f"{float(delivery_address.lat):.8f}",
            "lng": f"{float(delivery_address.lng):.8f}",
        },
        "items": [
            {
                "dish_id": dish.id,
                "quantity": int(cart_item.quantity),
                "unit_price_inr": int(dish.price),
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
                "allergens": (
                    None
                    if dish.allergens is None
                    else sorted(str(a) for a in dish.allergens)
                ),
                "is_available": bool(dish.is_available),
            }
            for cart_item, dish in sorted_items
        ],
        "pricing": {
            "subtotal_inr": int(subtotal_inr),
            "delivery_fee_inr": int(delivery_fee_inr),
            "tax_inr": int(tax_inr),
            "grand_total_inr": int(grand_total_inr),
        },
        "user_profile": {
            "diet": user_diet,
            "allergens": sorted(str(a) for a in user_allergens),
            "unsupported_allergens": sorted(
                str(a) for a in user_unsupported_allergens
            ),
            "budget_inr": user_budget_inr,
        },
        "request_max_total_inr": request_max_total_inr,
    }
    encoded = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def _lock_and_reload_user(session: AsyncSession, user_id: uuid.UUID) -> User:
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


async def _lock_cart_and_items(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> tuple[Cart | None, list[CartItem]]:
    cart = (
        await session.execute(
            select(Cart)
            .where(Cart.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if cart is None:
        return None, []
    items = list(
        (
            await session.execute(
                select(CartItem)
                .where(CartItem.cart_id == cart.id)
                .order_by(CartItem.dish_id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    return cart, items


async def _load_cart_restaurant_and_dishes(
    session: AsyncSession,
    restaurant_id: str,
    cart_items: Sequence[CartItem],
) -> tuple[Restaurant, list[tuple[CartItem, Dish]]]:
    restaurant = (
        await session.execute(
            select(Restaurant)
            .where(Restaurant.id == restaurant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if restaurant is None:
        raise AppError(
            code="RESOURCE_NOT_FOUND",
            message="Restaurant not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    dish_ids = [item.dish_id for item in cart_items]
    dishes = (
        await session.execute(
            select(Dish)
            .where(Dish.id.in_(dish_ids))
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    dish_by_id = {d.id: d for d in dishes}

    paired: list[tuple[CartItem, Dish]] = []
    for item in sorted(cart_items, key=lambda ci: ci.dish_id):
        dish = dish_by_id.get(item.dish_id)
        if dish is None:
            raise AppError(
                code="RESOURCE_NOT_FOUND",
                message=f"Dish {item.dish_id} not found.",
                status_code=status.HTTP_404_NOT_FOUND,
                details={"dish_id": item.dish_id},
            )
        paired.append((item, dish))
    return restaurant, paired


async def _resolve_order_delivery_address(
    session: AsyncSession,
    user_id: uuid.UUID,
    delivery_address_id: uuid.UUID | None,
) -> UserAddress:
    """Resolve an owned delivery address for order preview; never falls back to fake coords."""
    if delivery_address_id is not None:
        address = (
            await session.execute(
                select(UserAddress)
                .where(
                    UserAddress.id == delivery_address_id,
                    UserAddress.user_id == user_id,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if address is None:
            raise AppError(
                code="RESOURCE_NOT_FOUND",
                message="Delivery address not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )
        return address

    default_address = (
        await session.execute(
            select(UserAddress)
            .where(
                UserAddress.user_id == user_id,
                UserAddress.is_default.is_(True),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if default_address is None:
        raise AppError(
            code=REASON_DELIVERY_ADDRESS_REQUIRED,
            message="No saved default delivery address found. Please add a delivery address before previewing an order.",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return default_address


def _validate_restaurant_dishes_and_safety(
    user: User,
    restaurant: Restaurant,
    paired_items: Sequence[tuple[CartItem, Dish]],
) -> None:
    """Re-verify open restaurant, live dish availability, and SafetyGuardrailService."""
    if not restaurant.is_open:
        raise AppError(
            code=REASON_RESTAURANT_CLOSED,
            message=f"Restaurant {restaurant.id} ({restaurant.name}) is currently closed.",
            status_code=status.HTTP_409_CONFLICT,
            details={"restaurant_id": restaurant.id},
        )

    unavailable_ids = [
        dish.id for _, dish in paired_items if not dish.is_available
    ]
    if unavailable_ids:
        raise AppError(
            code=REASON_DISH_UNAVAILABLE,
            message="One or more items in your cart are currently unavailable.",
            status_code=status.HTTP_409_CONFLICT,
            details={"unavailable_dish_ids": unavailable_ids},
        )

    for _, dish in paired_items:
        SafetyGuardrailService.assert_dish_safe_for_user(user, dish)


async def _persist_confirmation_status_and_raise(
    session: AsyncSession,
    confirmation: OrderConfirmation,
    new_status: str,
    error: AppError,
) -> NoReturn:
    """Durably commit an EXPIRED/INVALIDATED confirmation transition before raising."""
    confirmation.status = new_status
    await session.commit()
    raise error


def _format_address_snapshot(address: UserAddress) -> str:
    return f"{address.label}: {address.address_line}, {address.city}"


async def preview_order(
    session: AsyncSession,
    user: User,
    payload: OrderPreviewRequest,
    *,
    settings: Settings,
    clock: ClockFn | None = None,
) -> OrderPreviewResponse:
    """Validate the authenticated user's live cart and issue a 5-min confirmation ID."""
    try:
        locked_user = await _lock_and_reload_user(session, user.id)
        conv_constraints = await resolve_conversation_constraints(
            session,
            locked_user,
            conversation_id=payload.conversation_id,
            fallback_to_latest=True,
        )
        effective_user = conv_constraints.effective_user
        effective_unsupported = list(conv_constraints.effective_unsupported_allergens)

        # Authoritative request cap: client input may tighten, never raise persisted cap (F-12).
        if (
            conv_constraints.active_max_total_inr is not None
            and payload.max_total_inr is not None
        ):
            effective_max_total_inr: int | None = min(
                conv_constraints.active_max_total_inr, payload.max_total_inr
            )
        elif conv_constraints.active_max_total_inr is not None:
            effective_max_total_inr = conv_constraints.active_max_total_inr
        else:
            effective_max_total_inr = payload.max_total_inr

        cart, cart_items = await _lock_cart_and_items(session, locked_user.id)

        if cart is None or not cart_items or cart.restaurant_id is None:
            raise AppError(
                code=REASON_CART_EMPTY,
                message="Cannot preview order because your cart is empty.",
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            )

        address = await _resolve_order_delivery_address(
            session,
            locked_user.id,
            payload.delivery_address_id,
        )

        restaurant, paired_items = await _load_cart_restaurant_and_dishes(
            session,
            cart.restaurant_id,
            cart_items,
        )
        _validate_restaurant_dishes_and_safety(
            effective_user,  # type: ignore[arg-type]
            restaurant,
            paired_items,
        )

        subtotal_inr = sum(dish.price * ci.quantity for ci, dish in paired_items)
        delivery_fee_inr = DEMO_DELIVERY_FEE_INR
        tax_inr = DEMO_TAX_INR
        grand_total_inr = subtotal_inr + delivery_fee_inr + tax_inr

        # Hard request-specific spending cap: reject without creating any confirmation.
        if (
            effective_max_total_inr is not None
            and grand_total_inr > effective_max_total_inr
        ):
            raise AppError(
                code=REASON_REQUEST_BUDGET_EXCEEDED,
                message=(
                    f"Order total (Rs. {grand_total_inr}) exceeds request budget "
                    f"limit (Rs. {effective_max_total_inr})."
                ),
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                details={
                    "grand_total_inr": grand_total_inr,
                    "max_total_inr": effective_max_total_inr,
                    "excess_inr": grand_total_inr - effective_max_total_inr,
                },
            )

        eta_minutes = ETAService.calculate_cart_eta_minutes(
            prep_minutes_list=[dish.prep_minutes for _, dish in paired_items],
            restaurant_lat=restaurant.lat,
            restaurant_lng=restaurant.lng,
            dest_lat=address.lat,
            dest_lng=address.lng,
        )

        requires_budget_override_ack = (
            locked_user.budget_inr is not None
            and grand_total_inr > locked_user.budget_inr
        )
        requires_high_value_ack = grand_total_inr > settings.high_value_threshold_inr

        snapshot_hash = compute_cart_snapshot_hash(
            user_id=locked_user.id,
            restaurant_id=restaurant.id,
            restaurant_is_open=restaurant.is_open,
            delivery_address=address,
            items=paired_items,
            subtotal_inr=subtotal_inr,
            delivery_fee_inr=delivery_fee_inr,
            tax_inr=tax_inr,
            grand_total_inr=grand_total_inr,
            user_diet=locked_user.diet,
            user_allergens=locked_user.allergens,
            user_unsupported_allergens=effective_unsupported,
            user_budget_inr=locked_user.budget_inr,
            request_max_total_inr=effective_max_total_inr,
        )

        now_utc = await get_authoritative_utc_now(session, clock)
        expires_at = now_utc + timedelta(seconds=settings.confirmation_ttl_seconds)
        confirmation_id = uuid.uuid4()

        preview_items = [
            PreviewItemResponse(
                dish_id=dish.id,
                dish_name=dish.name,
                quantity=ci.quantity,
                unit_price_inr=dish.price,
                line_total_inr=dish.price * ci.quantity,
                veg_type=dish.veg_type,  # type: ignore[arg-type]
                jain_friendly=dish.jain_friendly,
                allergens=None if dish.allergens is None else list(dish.allergens),
                prep_minutes=dish.prep_minutes,
            )
            for ci, dish in paired_items
        ]

        address_summary = PreviewAddressSummary(
            id=address.id,
            label=address.label,
            address_line=address.address_line,
            city=address.city,
            lat=address.lat,
            lng=address.lng,
        )

        snapshot_payload: dict[str, Any] = {
            "restaurant_id": restaurant.id,
            "restaurant_name": restaurant.name,
            "delivery_address": address_summary.model_dump(mode="json"),
            "items": [item.model_dump(mode="json") for item in preview_items],
            "subtotal_inr": subtotal_inr,
            "delivery_fee_inr": delivery_fee_inr,
            "tax_inr": tax_inr,
            "grand_total_inr": grand_total_inr,
            "eta_minutes": eta_minutes,
            "request_max_total_inr": effective_max_total_inr,
            "profile_budget_inr": locked_user.budget_inr,
            "conversation_id": (
                str(conv_constraints.conversation_id)
                if conv_constraints.conversation_id is not None
                else None
            ),
            "effective_unsupported_allergens": effective_unsupported,
        }

        confirmation = OrderConfirmation(
            id=confirmation_id,
            user_id=locked_user.id,
            cart_id=cart.id,
            restaurant_id=restaurant.id,
            delivery_address_id=address.id,
            cart_snapshot_hash=snapshot_hash,
            snapshot_payload=snapshot_payload,
            subtotal_inr=subtotal_inr,
            delivery_fee_inr=delivery_fee_inr,
            tax_inr=tax_inr,
            grand_total_inr=grand_total_inr,
            request_max_total_inr=effective_max_total_inr,
            eta_minutes=eta_minutes,
            requires_high_value_ack=requires_high_value_ack,
            requires_budget_override_ack=requires_budget_override_ack,
            status="PENDING",
            expires_at=expires_at,
            created_at=now_utc,
        )
        session.add(confirmation)
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    return OrderPreviewResponse(
        confirmation_id=confirmation_id,
        status="PENDING",
        created_at=now_utc,
        expires_at=expires_at,
        restaurant_id=restaurant.id,
        restaurant_name=restaurant.name,
        delivery_address=address_summary,
        items=preview_items,
        subtotal_inr=subtotal_inr,
        delivery_fee_inr=delivery_fee_inr,
        tax_inr=tax_inr,
        grand_total_inr=grand_total_inr,
        eta_minutes=eta_minutes,
        request_max_total_inr=effective_max_total_inr,
        profile_budget_inr=locked_user.budget_inr,
        requires_budget_override_ack=requires_budget_override_ack,
        high_value_threshold_inr=settings.high_value_threshold_inr,
        requires_high_value_ack=requires_high_value_ack,
    )


async def _hydrate_orders(
    session: AsyncSession,
    orders: Sequence[Order],
) -> list[OrderResponse]:
    """Hydrate orders with immutable item snapshots, status events & restaurant names (O(1) queries)."""
    if not orders:
        return []

    order_ids = [o.id for o in orders]
    # Reload fresh committed Order rows in one batched query so SQL-side
    # `onupdate=func.now()` columns (e.g. updated_at) are never expired.
    refreshed_rows = (
        await session.execute(
            select(Order)
            .where(Order.id.in_(order_ids))
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    order_by_id = {o.id: o for o in refreshed_rows}
    ordered_rows = [order_by_id[oid] for oid in order_ids if oid in order_by_id]
    restaurant_ids = list({o.restaurant_id for o in ordered_rows})

    rest_rows = (
        await session.execute(
            select(Restaurant.id, Restaurant.name).where(
                Restaurant.id.in_(restaurant_ids)
            )
        )
    ).all()
    rest_names = {row[0]: row[1] for row in rest_rows}

    item_rows = (
        await session.execute(
            select(OrderItem)
            .where(OrderItem.order_id.in_(order_ids))
            .order_by(OrderItem.dish_id.asc(), OrderItem.id.asc())
        )
    ).scalars().all()
    items_by_order: dict[uuid.UUID, list[OrderItemSnapshotResponse]] = defaultdict(list)
    for item in item_rows:
        items_by_order[item.order_id].append(
            OrderItemSnapshotResponse(
                id=item.id,
                dish_id=item.dish_id,
                dish_name=item.dish_name_snapshot,
                quantity=item.quantity,
                unit_price_inr=item.unit_price_inr,
                line_total_inr=item.line_total_inr,
                veg_type=item.veg_type_snapshot,  # type: ignore[arg-type]
                jain_friendly=item.jain_friendly_snapshot,
                allergens=(
                    None
                    if item.allergens_snapshot is None
                    else list(item.allergens_snapshot)
                ),
            )
        )

    event_rows = (
        await session.execute(
            select(OrderStatusEvent)
            .where(OrderStatusEvent.order_id.in_(order_ids))
            .order_by(OrderStatusEvent.occurred_at.asc(), OrderStatusEvent.id.asc())
        )
    ).scalars().all()
    events_by_order: dict[uuid.UUID, list[OrderStatusEventResponse]] = defaultdict(list)
    for ev in sorted(
        event_rows,
        key=lambda row: (
            row.occurred_at,
            LIFECYCLE_STATUS_RANK.get(row.status, 99),
            row.id,
        ),
    ):
        events_by_order[ev.order_id].append(
            OrderStatusEventResponse(
                id=ev.id,
                status=ev.status,  # type: ignore[arg-type]
                note=ev.note,
                occurred_at=ev.occurred_at,
            )
        )

    responses: list[OrderResponse] = []
    for order in ordered_rows:
        responses.append(
            OrderResponse(
                id=order.id,
                confirmation_id=order.confirmation_id,
                restaurant_id=order.restaurant_id,
                restaurant_name=rest_names.get(order.restaurant_id, order.restaurant_id),
                status=order.status,  # type: ignore[arg-type]
                delivery_address_snapshot=order.delivery_address_snapshot,
                delivery_lat=order.delivery_lat,
                delivery_lng=order.delivery_lng,
                subtotal_inr=order.subtotal_inr,
                delivery_fee_inr=order.delivery_fee_inr,
                tax_inr=order.tax_inr,
                grand_total_inr=order.grand_total_inr,
                eta_minutes=order.eta_minutes,
                placed_at=order.placed_at,
                cancelled_at=order.cancelled_at,
                updated_at=order.updated_at,
                items=items_by_order.get(order.id, []),
                status_events=events_by_order.get(order.id, []),
            )
        )
    return responses


async def place_order(
    session: AsyncSession,
    user: User,
    payload: OrderPlaceRequest,
    *,
    settings: Settings,
    clock: ClockFn | None = None,
) -> OrderResponse:
    """Atomically verify a single-use confirmation and place an order in one ACID transaction."""
    order: Order | None = None
    try:
        # Strict lock order: users -> carts -> cart_items -> order_confirmations.
        locked_user = await _lock_and_reload_user(session, user.id)
        cart, cart_items = await _lock_cart_and_items(session, locked_user.id)

        confirmation = (
            await session.execute(
                select(OrderConfirmation)
                .where(
                    OrderConfirmation.id == payload.confirmation_id,
                    OrderConfirmation.user_id == locked_user.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

        # Uniform non-disclosing 404 for unknown or another user's confirmation.
        if confirmation is None:
            raise AppError(
                code=REASON_CONFIRMATION_INVALID,
                message="Order confirmation not found or invalid.",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        if confirmation.status == "CONSUMED":
            raise AppError(
                code=REASON_CONFIRMATION_ALREADY_USED,
                message="Order confirmation has already been used.",
                status_code=status.HTTP_409_CONFLICT,
            )
        if confirmation.status == "EXPIRED":
            raise AppError(
                code=REASON_CONFIRMATION_EXPIRED,
                message="Order confirmation has expired. Please preview your order again.",
                status_code=status.HTTP_410_GONE,
            )
        if confirmation.status == "INVALIDATED":
            raise AppError(
                code=REASON_CART_MODIFIED_SINCE_PREVIEW,
                message="Order confirmation was invalidated because the cart or constraints changed. Please preview your order again.",
                status_code=status.HTTP_409_CONFLICT,
            )

        now_utc = await get_authoritative_utc_now(session, clock)
        expires_at_utc = (
            confirmation.expires_at.replace(tzinfo=timezone.utc)
            if confirmation.expires_at.tzinfo is None
            else confirmation.expires_at.astimezone(timezone.utc)
        )
        if now_utc > expires_at_utc:
            await _persist_confirmation_status_and_raise(
                session,
                confirmation,
                "EXPIRED",
                AppError(
                    code=REASON_CONFIRMATION_EXPIRED,
                    message="Order confirmation has expired. Please preview your order again.",
                    status_code=status.HTTP_410_GONE,
                ),
            )

        if (
            cart is None
            or not cart_items
            or cart.restaurant_id != confirmation.restaurant_id
        ):
            await _persist_confirmation_status_and_raise(
                session,
                confirmation,
                "INVALIDATED",
                AppError(
                    code=REASON_CART_MODIFIED_SINCE_PREVIEW,
                    message="Cart contents have changed since preview. Please preview your order again.",
                    status_code=status.HTTP_409_CONFLICT,
                ),
            )

        if confirmation.delivery_address_id is None:
            await _persist_confirmation_status_and_raise(
                session,
                confirmation,
                "INVALIDATED",
                AppError(
                    code=REASON_CART_MODIFIED_SINCE_PREVIEW,
                    message="Delivery address from preview is no longer available. Please preview your order again.",
                    status_code=status.HTTP_409_CONFLICT,
                ),
            )

        address = (
            await session.execute(
                select(UserAddress)
                .where(
                    UserAddress.id == confirmation.delivery_address_id,
                    UserAddress.user_id == locked_user.id,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if address is None:
            await _persist_confirmation_status_and_raise(
                session,
                confirmation,
                "INVALIDATED",
                AppError(
                    code=REASON_CART_MODIFIED_SINCE_PREVIEW,
                    message="Delivery address from preview is no longer available. Please preview your order again.",
                    status_code=status.HTTP_409_CONFLICT,
                ),
            )

        # Resolve active conversation unsupported allergens (explicit payload, preview-linked, or latest) (F-11).
        preview_conv_id: uuid.UUID | None = None
        if isinstance(confirmation.snapshot_payload, dict):
            raw_pcid = confirmation.snapshot_payload.get("conversation_id")
            if isinstance(raw_pcid, str) and raw_pcid.strip():
                try:
                    preview_conv_id = uuid.UUID(raw_pcid.strip())
                except ValueError:
                    preview_conv_id = None

        merged_conv_unsupported: set[str] = set()
        if payload.conversation_id is not None:
            req_constraints = await resolve_conversation_constraints(
                session,
                locked_user,
                conversation_id=payload.conversation_id,
                fallback_to_latest=False,
            )
            merged_conv_unsupported.update(req_constraints.conversation_unsupported_allergens)
        if preview_conv_id is not None and preview_conv_id != payload.conversation_id:
            try:
                prev_constraints = await resolve_conversation_constraints(
                    session,
                    locked_user,
                    conversation_id=preview_conv_id,
                    fallback_to_latest=False,
                )
                merged_conv_unsupported.update(
                    prev_constraints.conversation_unsupported_allergens
                )
            except AppError:
                pass
        if payload.conversation_id is None and preview_conv_id is None:
            latest_constraints = await resolve_conversation_constraints(
                session,
                locked_user,
                conversation_id=None,
                fallback_to_latest=True,
            )
            merged_conv_unsupported.update(
                latest_constraints.conversation_unsupported_allergens
            )

        effective_unsupported = sorted(
            set(locked_user.unsupported_allergens or []) | merged_conv_unsupported
        )
        effective_user = build_effective_safety_user(locked_user, effective_unsupported)

        restaurant, paired_items = await _load_cart_restaurant_and_dishes(
            session,
            cart.restaurant_id,
            cart_items,
        )
        try:
            _validate_restaurant_dishes_and_safety(
                effective_user,  # type: ignore[arg-type]
                restaurant,
                paired_items,
            )
        except AppError as safety_exc:
            if safety_exc.code == "ALLERGEN_UNVERIFIABLE" and merged_conv_unsupported:
                await _persist_confirmation_status_and_raise(
                    session, confirmation, "INVALIDATED", safety_exc
                )
            raise

        subtotal_inr = sum(dish.price * ci.quantity for ci, dish in paired_items)
        delivery_fee_inr = DEMO_DELIVERY_FEE_INR
        tax_inr = DEMO_TAX_INR
        grand_total_inr = subtotal_inr + delivery_fee_inr + tax_inr

        # Revalidate persisted request-specific max_total_inr before snapshot check.
        if (
            confirmation.request_max_total_inr is not None
            and grand_total_inr > confirmation.request_max_total_inr
        ):
            await _persist_confirmation_status_and_raise(
                session,
                confirmation,
                "INVALIDATED",
                AppError(
                    code=REASON_REQUEST_BUDGET_EXCEEDED,
                    message=(
                        f"Current order total (Rs. {grand_total_inr}) exceeds the "
                        f"request spending cap (Rs. {confirmation.request_max_total_inr})."
                    ),
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    details={
                        "grand_total_inr": grand_total_inr,
                        "max_total_inr": confirmation.request_max_total_inr,
                    },
                ),
            )

        # Recompute canonical snapshot hash and reject any mutation since preview.
        live_hash = compute_cart_snapshot_hash(
            user_id=locked_user.id,
            restaurant_id=restaurant.id,
            restaurant_is_open=restaurant.is_open,
            delivery_address=address,
            items=paired_items,
            subtotal_inr=subtotal_inr,
            delivery_fee_inr=delivery_fee_inr,
            tax_inr=tax_inr,
            grand_total_inr=grand_total_inr,
            user_diet=locked_user.diet,
            user_allergens=locked_user.allergens,
            user_unsupported_allergens=effective_unsupported,
            user_budget_inr=locked_user.budget_inr,
            request_max_total_inr=confirmation.request_max_total_inr,
        )
        if live_hash != confirmation.cart_snapshot_hash:
            await _persist_confirmation_status_and_raise(
                session,
                confirmation,
                "INVALIDATED",
                AppError(
                    code=REASON_CART_MODIFIED_SINCE_PREVIEW,
                    message="Order snapshot has changed since preview. Please preview your order again.",
                    status_code=status.HTTP_409_CONFLICT,
                ),
            )

        # Verify explicit acknowledgments (confirmation remains PENDING so user can confirm).
        requires_high_value_ack = grand_total_inr > settings.high_value_threshold_inr
        requires_budget_override_ack = (
            locked_user.budget_inr is not None
            and grand_total_inr > locked_user.budget_inr
        )

        if requires_high_value_ack and not payload.high_value_ack:
            raise AppError(
                code=REASON_HIGH_VALUE_ACK_REQUIRED,
                message=(
                    f"Order total (Rs. {grand_total_inr}) exceeds Rs. "
                    f"{settings.high_value_threshold_inr} and requires explicit high_value_ack=true."
                ),
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                details={
                    "grand_total_inr": grand_total_inr,
                    "high_value_threshold_inr": settings.high_value_threshold_inr,
                    "requires_high_value_ack": True,
                    "requires_budget_override_ack": requires_budget_override_ack,
                },
            )

        if requires_budget_override_ack and not payload.budget_override_ack:
            raise AppError(
                code=REASON_BUDGET_EXCEEDED_ACK_REQUIRED,
                message=(
                    f"Order total (Rs. {grand_total_inr}) exceeds your profile budget "
                    f"(Rs. {locked_user.budget_inr}) and requires explicit budget_override_ack=true."
                ),
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                details={
                    "grand_total_inr": grand_total_inr,
                    "profile_budget_inr": locked_user.budget_inr,
                    "requires_high_value_ack": requires_high_value_ack,
                    "requires_budget_override_ack": True,
                },
            )

        eta_minutes = ETAService.calculate_cart_eta_minutes(
            prep_minutes_list=[dish.prep_minutes for _, dish in paired_items],
            restaurant_lat=restaurant.lat,
            restaurant_lng=restaurant.lng,
            dest_lat=address.lat,
            dest_lng=address.lng,
        )

        order = Order(
            id=uuid.uuid4(),
            user_id=locked_user.id,
            restaurant_id=restaurant.id,
            confirmation_id=confirmation.id,
            delivery_address_snapshot=_format_address_snapshot(address),
            delivery_lat=address.lat,
            delivery_lng=address.lng,
            subtotal_inr=subtotal_inr,
            delivery_fee_inr=delivery_fee_inr,
            tax_inr=tax_inr,
            grand_total_inr=grand_total_inr,
            eta_minutes=eta_minutes,
            status="PLACED",
            placed_at=now_utc,
            cancelled_at=None,
            updated_at=now_utc,
        )
        session.add(order)
        await session.flush()

        for ci, dish in paired_items:
            session.add(
                OrderItem(
                    order_id=order.id,
                    dish_id=dish.id,
                    dish_name_snapshot=dish.name,
                    unit_price_inr=dish.price,
                    quantity=ci.quantity,
                    line_total_inr=dish.price * ci.quantity,
                    veg_type_snapshot=dish.veg_type,
                    jain_friendly_snapshot=dish.jain_friendly,
                    allergens_snapshot=(
                        None if dish.allergens is None else list(dish.allergens)
                    ),
                )
            )

        session.add(
            OrderStatusEvent(
                order_id=order.id,
                status="PLACED",
                note="Order placed.",
                occurred_at=now_utc,
            )
        )

        confirmation.status = "CONSUMED"
        confirmation.consumed_at = now_utc

        # Invalidate any other PENDING confirmations for this user since cart is clearing.
        await session.execute(
            update(OrderConfirmation)
            .where(
                OrderConfirmation.user_id == locked_user.id,
                OrderConfirmation.status == "PENDING",
                OrderConfirmation.id != confirmation.id,
            )
            .values(status="INVALIDATED")
        )

        # Clear cart atomically inside the same transaction.
        await session.execute(
            delete(CartItem)
            .where(CartItem.cart_id == cart.id)
            .execution_options(synchronize_session=False)
        )
        cart.restaurant_id = None
        cart.version += 1
        cart.updated_at = now_utc

        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if _is_confirmation_unique_violation(exc):
            raise AppError(
                code=REASON_CONFIRMATION_ALREADY_USED,
                message="Order confirmation has already been used.",
                status_code=status.HTTP_409_CONFLICT,
            ) from exc
        raise
    except Exception:
        await session.rollback()
        raise

    hydrated = await _hydrate_orders(session, [order])
    return hydrated[0]


async def list_orders(
    session: AsyncSession,
    user: User,
    *,
    settings: Settings,
    clock: ClockFn | None = None,
    limit: int = 20,
    offset: int = 0,
) -> OrderListResponse:
    """List paginated orders for the authenticated user without locking terminal orders (F-19).

    Read-path scalability guarantees:
    - Bounded `limit` / `offset` pagination ordered newest-first (`placed_at DESC, id DESC`).
    - Terminal orders (`DELIVERED`, `CANCELLED`) and active orders not yet due for a
      lifecycle transition are NEVER locked with `FOR UPDATE` and trigger ZERO write commits.
    - When non-terminal orders on the page are due for advancement, ONLY those orders are
      locked (`ORDER BY id ASC FOR UPDATE`) and their existing `order_status_events` are
      batch-fetched in a single `IN` query (zero N+1 queries).
    """
    from sqlalchemy import func as sa_func

    user_id = user.id

    total = int(
        (
            await session.execute(
                select(sa_func.count(Order.id)).where(Order.user_id == user_id)
            )
        ).scalar_one()
    )

    if total == 0 or offset >= total:
        await session.rollback()
        return OrderListResponse(
            orders=[],
            total=total,
            limit=limit,
            offset=offset,
            has_more=False,
        )

    orders = list(
        (
            await session.execute(
                select(Order)
                .where(Order.user_id == user_id)
                .order_by(Order.placed_at.desc(), Order.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    non_terminal = [o for o in orders if o.status not in TERMINAL_STATUSES]
    if non_terminal:
        now_utc = await get_authoritative_utc_now(session, clock)
        due_ids = [
            o.id
            for o in non_terminal
            if has_due_lifecycle_transition(o, now_utc=now_utc, settings=settings)
        ]
        if due_ids:
            page_order_ids = [o.id for o in orders]
            try:
                locked_orders = list(
                    (
                        await session.execute(
                            select(Order)
                            .where(
                                Order.id.in_(due_ids),
                                Order.user_id == user_id,
                                Order.status.notin_(TERMINAL_STATUSES),
                            )
                            .order_by(Order.id.asc())
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    )
                    .scalars()
                    .all()
                )
                if locked_orders:
                    locked_ids = [o.id for o in locked_orders]
                    # Batch-fetch existing status events across all locked orders (1 query, zero N+1).
                    existing_by_order: dict[uuid.UUID, set[str]] = {
                        oid: set() for oid in locked_ids
                    }
                    event_rows = (
                        await session.execute(
                            select(
                                OrderStatusEvent.order_id,
                                OrderStatusEvent.status,
                            ).where(OrderStatusEvent.order_id.in_(locked_ids))
                        )
                    ).all()
                    for oid, st in event_rows:
                        existing_by_order[oid].add(st)

                    any_advanced = False
                    for locked_order in locked_orders:
                        if await advance_locked_order_lifecycle(
                            session,
                            locked_order,
                            now_utc=now_utc,
                            settings=settings,
                            existing_statuses=existing_by_order[locked_order.id],
                        ):
                            any_advanced = True

                    if any_advanced:
                        await session.commit()
                        locked_map = {o.id: o for o in locked_orders}
                        orders = [locked_map.get(o.id, o) for o in orders]
                    else:
                        await session.rollback()
                        reloaded_map = {
                            o.id: o
                            for o in (
                                await session.execute(
                                    select(Order).where(
                                        Order.id.in_(page_order_ids),
                                        Order.user_id == user_id,
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        }
                        orders = [
                            reloaded_map[oid]
                            for oid in page_order_ids
                            if oid in reloaded_map
                        ]
                else:
                    await session.rollback()
                    reloaded_map = {
                        o.id: o
                        for o in (
                            await session.execute(
                                select(Order).where(
                                    Order.id.in_(page_order_ids),
                                    Order.user_id == user_id,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    }
                    orders = [
                        reloaded_map[oid]
                        for oid in page_order_ids
                        if oid in reloaded_map
                    ]
            except Exception:
                await session.rollback()
                raise

    hydrated = await _hydrate_orders(session, orders)
    await session.rollback()
    return OrderListResponse(
        orders=hydrated,
        total=total,
        limit=limit,
        offset=offset,
        has_more=(offset + len(hydrated) < total),
    )


async def get_order(
    session: AsyncSession,
    user: User,
    order_id: uuid.UUID,
    *,
    settings: Settings,
    clock: ClockFn | None = None,
) -> OrderResponse:
    """Retrieve one owned order; avoids locking/writing when terminal or no stage is due (F-19)."""
    user_id = user.id
    order = (
        await session.execute(
            select(Order).where(Order.id == order_id, Order.user_id == user_id)
        )
    ).scalar_one_or_none()
    if order is None:
        await session.rollback()
        raise AppError(
            code="RESOURCE_NOT_FOUND",
            message="Order not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if order.status not in TERMINAL_STATUSES:
        now_utc = await get_authoritative_utc_now(session, clock)
        if has_due_lifecycle_transition(order, now_utc=now_utc, settings=settings):
            try:
                locked_order = (
                    await session.execute(
                        select(Order)
                        .where(Order.id == order_id, Order.user_id == user_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
                if locked_order is not None:
                    advanced = await advance_locked_order_lifecycle(
                        session, locked_order, now_utc=now_utc, settings=settings
                    )
                    if advanced:
                        await session.commit()
                        order = locked_order
                    else:
                        await session.rollback()
                        reloaded = (
                            await session.execute(
                                select(Order).where(
                                    Order.id == order_id,
                                    Order.user_id == user_id,
                                )
                            )
                        ).scalar_one_or_none()
                        if reloaded is None:
                            await session.rollback()
                            raise AppError(
                                code="RESOURCE_NOT_FOUND",
                                message="Order not found.",
                                status_code=status.HTTP_404_NOT_FOUND,
                            )
                        order = reloaded
                else:
                    await session.rollback()
                    reloaded = (
                        await session.execute(
                            select(Order).where(
                                Order.id == order_id,
                                Order.user_id == user_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if reloaded is None:
                        await session.rollback()
                        raise AppError(
                            code="RESOURCE_NOT_FOUND",
                            message="Order not found.",
                            status_code=status.HTTP_404_NOT_FOUND,
                        )
                    order = reloaded
            except Exception:
                await session.rollback()
                raise

    hydrated = await _hydrate_orders(session, [order])
    await session.rollback()
    return hydrated[0]


async def cancel_order(
    session: AsyncSession,
    user: User,
    order_id: uuid.UUID,
    payload: OrderCancelRequest | None = None,
    *,
    settings: Settings,
    clock: ClockFn | None = None,
) -> OrderResponse:
    """Cancel an owned order strictly within the PLACED/ACCEPTED cancellation window."""
    try:
        order = (
            await session.execute(
                select(Order)
                .where(Order.id == order_id, Order.user_id == user.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if order is None:
            raise AppError(
                code="RESOURCE_NOT_FOUND",
                message="Order not found.",
                status_code=status.HTTP_404_NOT_FOUND,
            )

        now_utc = await get_authoritative_utc_now(session, clock)
        advanced = await advance_locked_order_lifecycle(
            session, order, now_utc=now_utc, settings=settings
        )

        if order.status not in CANCELLABLE_STATUSES:
            if advanced:
                await session.commit()
            reason_msg = (
                "Order has already been cancelled."
                if order.status == "CANCELLED"
                else (
                    f"Order cannot be cancelled once it reaches {order.status} status. "
                    "Cancellation is only allowed in PLACED or ACCEPTED states."
                )
            )
            raise AppError(
                code=REASON_ORDER_NOT_CANCELLABLE,
                message=reason_msg,
                status_code=status.HTTP_409_CONFLICT,
                details={"order_id": str(order.id), "status": order.status},
            )

        note = (
            f"Cancelled by user: {payload.reason}"
            if payload is not None and payload.reason
            else "Cancelled by user."
        )
        order.status = "CANCELLED"
        order.cancelled_at = now_utc
        order.updated_at = now_utc
        session.add(
            OrderStatusEvent(
                order_id=order.id,
                status="CANCELLED",
                note=note,
                occurred_at=now_utc,
            )
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    hydrated = await _hydrate_orders(session, [order])
    return hydrated[0]
