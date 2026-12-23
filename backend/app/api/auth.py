"""Authentication REST endpoints: register, login, and current user."""

from fastapi import APIRouter, status

from app.api.deps import CurrentUserDep, DbSessionDep, SettingsDep
from app.schemas.auth import AuthTokenResponse, LoginRequest, RegisterRequest, UserResponse
from app.services.auth_service import login_user, register_user

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=AuthTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register_endpoint(
    payload: RegisterRequest,
    session: DbSessionDep,
    settings: SettingsDep,
) -> AuthTokenResponse:
    """Create a new user account, default city-centroid address, and signed JWT."""
    user, token, expires_in = await register_user(session, payload, settings)
    return AuthTokenResponse(
        access_token=token,
        expires_in=expires_in,
        user=UserResponse.model_validate(user),
    )


@router.post(
    "/login",
    response_model=AuthTokenResponse,
    status_code=status.HTTP_200_OK,
)
async def login_endpoint(
    payload: LoginRequest,
    session: DbSessionDep,
    settings: SettingsDep,
) -> AuthTokenResponse:
    """Authenticate an existing account with email/password and return a signed JWT."""
    user, token, expires_in = await login_user(session, payload, settings)
    return AuthTokenResponse(
        access_token=token,
        expires_in=expires_in,
        user=UserResponse.model_validate(user),
    )


@router.get(
    "/me",
    response_model=UserResponse,
    status_code=status.HTTP_200_OK,
)
async def me_endpoint(current_user: CurrentUserDep) -> UserResponse:
    """Return the live authenticated user profile."""
    return UserResponse.model_validate(current_user)
