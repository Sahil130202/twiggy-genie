"""Profile and saved delivery-address domain service with atomic single-default invariants."""

import uuid

from fastapi import status
from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import CITY_CENTROIDS, partition_allergens
from app.core.errors import AppError
from app.models.order import OrderConfirmation
from app.models.user import User, UserAddress
from app.schemas.profile import (
    AddressCreateRequest,
    AddressUpdateRequest,
    ProfileUpdateRequest,
)


def build_city_centroid_address(user_id: uuid.UUID, city: str) -> UserAddress:
    """Construct default UserAddress using exact documented dataset city centroids."""
    lat, lng = CITY_CENTROIDS[city]
    return UserAddress(
        user_id=user_id,
        label="Default",
        address_line=f"{city} City Center (Default)",
        city=city,
        lat=lat,
        lng=lng,
        is_default=True,
    )


async def _lock_user_row(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Serialize concurrent address mutations per user using a row-level lock on users."""
    row = (
        await session.execute(select(User.id).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if row is None:
        raise AppError(
            code="UNAUTHORIZED",
            message="Invalid or expired authentication token.",
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Bearer"},
        )


async def update_user_profile(
    session: AsyncSession,
    user: User,
    payload: ProfileUpdateRequest,
) -> User:
    """Apply deterministic partial update to the authenticated user's profile.

    Concurrency & checkout integrity (F-02):
    - Acquires a row-level lock on `users` (`FOR UPDATE`) consistent with the
      global `users -> ... -> order_confirmations` lock hierarchy.
    - Whenever safety or budget preferences (`diet`, `allergens`,
      `unsupported_allergens`, `budget_inr`) actually change, atomically marks
      all `PENDING` `order_confirmations` for this user as `INVALIDATED` so
      toggling preferences away and back cannot resurrect a stale confirmation.

    Allergen update rules:
    - Omitted fields remain untouched.
    - Updating `allergens` alone partitions input into canonical vs unsupported, sets
      `user.allergens`, and preserves existing `user.unsupported_allergens` (unioned
      with any unrecognized tags supplied in `allergens`).
    - Updating `unsupported_allergens` alone replaces `user.unsupported_allergens`
      with the unrecognized portion while unioning any canonical tags into `user.allergens`.
    - Updating both `allergens` and `unsupported_allergens` partitions their union and
      replaces both lists deterministically.
    """
    locked_user = (
        await session.execute(
            select(User)
            .where(User.id == user.id)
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

    before_safety_budget = (
        locked_user.diet,
        list(locked_user.allergens),
        list(locked_user.unsupported_allergens),
        locked_user.budget_inr,
    )

    fields_set = payload.model_fields_set

    if "full_name" in fields_set and payload.full_name is not None:
        locked_user.full_name = payload.full_name
    if "diet" in fields_set and payload.diet is not None:
        locked_user.diet = payload.diet
    if "city" in fields_set and payload.city is not None:
        locked_user.city = payload.city
    if "budget_inr" in fields_set:
        locked_user.budget_inr = payload.budget_inr
    if "max_spice_level" in fields_set:
        locked_user.max_spice_level = payload.max_spice_level

    has_allergens = "allergens" in fields_set
    has_unsupported = "unsupported_allergens" in fields_set

    if has_allergens and has_unsupported:
        combined = [*(payload.allergens or []), *(payload.unsupported_allergens or [])]
        supported, unsupported = partition_allergens(combined)
        locked_user.allergens = supported
        locked_user.unsupported_allergens = unsupported
    elif has_allergens:
        supported, incoming_unsupported = partition_allergens(payload.allergens or [])
        locked_user.allergens = supported
        locked_user.unsupported_allergens = sorted(
            set(locked_user.unsupported_allergens) | set(incoming_unsupported)
        )
    elif has_unsupported:
        incoming_supported, unsupported = partition_allergens(
            payload.unsupported_allergens or []
        )
        locked_user.unsupported_allergens = unsupported
        locked_user.allergens = sorted(set(locked_user.allergens) | set(incoming_supported))

    after_safety_budget = (
        locked_user.diet,
        list(locked_user.allergens),
        list(locked_user.unsupported_allergens),
        locked_user.budget_inr,
    )
    if after_safety_budget != before_safety_budget:
        await session.execute(
            update(OrderConfirmation)
            .where(
                OrderConfirmation.user_id == locked_user.id,
                OrderConfirmation.status == "PENDING",
            )
            .values(status="INVALIDATED")
        )

    await session.commit()
    await session.refresh(locked_user)
    return locked_user


async def list_user_addresses(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> list[UserAddress]:
    """Return all addresses belonging to user_id, default first then newest."""
    result = await session.execute(
        select(UserAddress)
        .where(UserAddress.user_id == user_id)
        .order_by(desc(UserAddress.is_default), desc(UserAddress.created_at))
    )
    return list(result.scalars().all())


async def create_user_address(
    session: AsyncSession,
    user_id: uuid.UUID,
    payload: AddressCreateRequest,
) -> UserAddress:
    """Create a delivery address while maintaining the single-default invariant atomically."""
    await _lock_user_row(session, user_id)

    existing_count = len(
        (
            await session.execute(
                select(UserAddress.id).where(UserAddress.user_id == user_id)
            )
        )
        .scalars()
        .all()
    )
    make_default = payload.is_default or existing_count == 0

    if make_default:
        await session.execute(
            update(UserAddress)
            .where(UserAddress.user_id == user_id, UserAddress.is_default.is_(True))
            .values(is_default=False)
        )

    address = UserAddress(
        user_id=user_id,
        label=payload.label,
        address_line=payload.address_line,
        city=payload.city,
        lat=payload.lat,
        lng=payload.lng,
        is_default=make_default,
    )
    session.add(address)
    await session.commit()
    await session.refresh(address)
    return address


async def update_user_address(
    session: AsyncSession,
    user_id: uuid.UUID,
    address_id: uuid.UUID,
    payload: AddressUpdateRequest,
) -> UserAddress:
    """Update an owned address; returns 404 if missing or owned by another user."""
    await _lock_user_row(session, user_id)

    address = (
        await session.execute(
            select(UserAddress).where(
                UserAddress.id == address_id,
                UserAddress.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if address is None:
        raise AppError(
            code="RESOURCE_NOT_FOUND",
            message="Delivery address not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    fields_set = payload.model_fields_set
    if "label" in fields_set and payload.label is not None:
        address.label = payload.label
    if "address_line" in fields_set and payload.address_line is not None:
        address.address_line = payload.address_line
    if "city" in fields_set and payload.city is not None:
        address.city = payload.city
    if "lat" in fields_set and payload.lat is not None:
        address.lat = payload.lat
    if "lng" in fields_set and payload.lng is not None:
        address.lng = payload.lng

    if "is_default" in fields_set and payload.is_default is not None:
        if payload.is_default and not address.is_default:
            await session.execute(
                update(UserAddress)
                .where(
                    UserAddress.user_id == user_id,
                    UserAddress.is_default.is_(True),
                    UserAddress.id != address.id,
                )
                .values(is_default=False)
            )
            address.is_default = True
        elif not payload.is_default and address.is_default:
            address.is_default = False
            await session.flush()
            replacement = (
                await session.execute(
                    select(UserAddress)
                    .where(
                        UserAddress.user_id == user_id,
                        UserAddress.id != address.id,
                    )
                    .order_by(desc(UserAddress.created_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if replacement is not None:
                replacement.is_default = True

    await session.commit()
    await session.refresh(address)
    return address


async def delete_user_address(
    session: AsyncSession,
    user_id: uuid.UUID,
    address_id: uuid.UUID,
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """Delete an owned address; returns 404 if missing or not owned.

    If the deleted address was the default, promotes the most recently created
    remaining address atomically. Deleting the last remaining address succeeds cleanly.
    """
    await _lock_user_row(session, user_id)

    address = (
        await session.execute(
            select(UserAddress).where(
                UserAddress.id == address_id,
                UserAddress.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if address is None:
        raise AppError(
            code="RESOURCE_NOT_FOUND",
            message="Delivery address not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    was_default = address.is_default
    deleted_id = address.id
    await session.delete(address)
    await session.flush()

    new_default_id: uuid.UUID | None = None
    if was_default:
        replacement = (
            await session.execute(
                select(UserAddress)
                .where(UserAddress.user_id == user_id)
                .order_by(desc(UserAddress.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        if replacement is not None:
            replacement.is_default = True
            new_default_id = replacement.id

    await session.commit()
    return deleted_id, new_default_id
