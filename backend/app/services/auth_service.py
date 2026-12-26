"""User registration and login authentication domain service."""

from fastapi import status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import normalize_email, partition_allergens
from app.core.errors import AppError
from app.core.security import (
    hash_password_async,
    mint_access_token,
    verify_dummy_password_async,
    verify_password_async,
)
from app.models.user import User
from app.schemas.auth import LoginRequest, RegisterRequest
from app.services.profile_service import build_city_centroid_address


async def register_user(
    session: AsyncSession,
    payload: RegisterRequest,
    settings: Settings,
) -> tuple[User, str, int]:
    """Register a new user, create a default city-centroid address, and mint a JWT."""
    email = normalize_email(str(payload.email))
    supported_allergens, unsupported_allergens = partition_allergens(payload.allergens)
    password_hash = await hash_password_async(payload.password)

    user = User(
        email=email,
        password_hash=password_hash,
        full_name=payload.full_name,
        diet=payload.diet,
        allergens=supported_allergens,
        unsupported_allergens=unsupported_allergens,
        city=payload.city,
        budget_inr=payload.budget_inr,
        max_spice_level=payload.max_spice_level,
        is_eval_user=False,
    )
    session.add(user)

    try:
        await session.flush()
        session.add(build_city_centroid_address(user.id, user.city))
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise AppError(
            code="EMAIL_ALREADY_REGISTERED",
            message="An account with this email address already exists.",
            status_code=status.HTTP_409_CONFLICT,
        ) from exc

    await session.refresh(user)
    token, expires_in = mint_access_token(user.id, settings)
    return user, token, expires_in


async def login_user(
    session: AsyncSession,
    payload: LoginRequest,
    settings: Settings,
) -> tuple[User, str, int]:
    """Authenticate an existing non-eval user by email/password and mint a JWT."""
    email = normalize_email(str(payload.email))
    user = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()

    if user is None:
        await verify_dummy_password_async(payload.password)
        raise AppError(
            code="INVALID_CREDENTIALS",
            message="Invalid email or password.",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    password_ok = (
        False
        if user.is_eval_user
        else await verify_password_async(payload.password, user.password_hash)
    )
    if not password_ok:
        raise AppError(
            code="INVALID_CREDENTIALS",
            message="Invalid email or password.",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    token, expires_in = mint_access_token(user.id, settings)
    return user, token, expires_in
