"""Authenticated user preference profile and saved delivery-address CRUD routes."""

import uuid

from fastapi import APIRouter, status

from app.api.deps import CurrentUserDep, DbSessionDep
from app.schemas.profile import (
    AddressCreateRequest,
    AddressDeleteResponse,
    AddressListResponse,
    AddressResponse,
    AddressUpdateRequest,
    ProfileResponse,
    ProfileUpdateRequest,
)
from app.services.profile_service import (
    create_user_address,
    delete_user_address,
    list_user_addresses,
    update_user_address,
    update_user_profile,
)

router = APIRouter(prefix="/api/profile", tags=["profile"])


@router.get(
    "",
    response_model=ProfileResponse,
    status_code=status.HTTP_200_OK,
)
async def get_profile_endpoint(current_user: CurrentUserDep) -> ProfileResponse:
    """Return the authenticated user's preference profile."""
    return ProfileResponse.model_validate(current_user)


@router.put(
    "",
    response_model=ProfileResponse,
    status_code=status.HTTP_200_OK,
)
async def update_profile_endpoint(
    payload: ProfileUpdateRequest,
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> ProfileResponse:
    """Partially update the authenticated user's preference profile."""
    updated = await update_user_profile(session, current_user, payload)
    return ProfileResponse.model_validate(updated)


@router.get(
    "/addresses",
    response_model=AddressListResponse,
    status_code=status.HTTP_200_OK,
)
async def list_addresses_endpoint(
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> AddressListResponse:
    """List saved delivery addresses owned by the authenticated user."""
    addresses = await list_user_addresses(session, current_user.id)
    return AddressListResponse(
        addresses=[AddressResponse.model_validate(addr) for addr in addresses]
    )


@router.post(
    "/addresses",
    response_model=AddressResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_address_endpoint(
    payload: AddressCreateRequest,
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> AddressResponse:
    """Create a saved delivery address for the authenticated user."""
    created = await create_user_address(session, current_user.id, payload)
    return AddressResponse.model_validate(created)


@router.put(
    "/addresses/{address_id}",
    response_model=AddressResponse,
    status_code=status.HTTP_200_OK,
)
async def update_address_endpoint(
    address_id: uuid.UUID,
    payload: AddressUpdateRequest,
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> AddressResponse:
    """Update a saved delivery address owned by the authenticated user."""
    updated = await update_user_address(session, current_user.id, address_id, payload)
    return AddressResponse.model_validate(updated)


@router.delete(
    "/addresses/{address_id}",
    response_model=AddressDeleteResponse,
    status_code=status.HTTP_200_OK,
)
async def delete_address_endpoint(
    address_id: uuid.UUID,
    current_user: CurrentUserDep,
    session: DbSessionDep,
) -> AddressDeleteResponse:
    """Delete a saved delivery address owned by the authenticated user."""
    deleted_id, new_default_id = await delete_user_address(
        session, current_user.id, address_id
    )
    return AddressDeleteResponse(
        deleted=True,
        deleted_address_id=deleted_id,
        new_default_address_id=new_default_id,
    )
