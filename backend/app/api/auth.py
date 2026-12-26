"""Authentication REST endpoints: register, login, logout (revocation), and current user."""

from fastapi import APIRouter, Request, status

from app.api.deps import CurrentUserDep, DbSessionDep, SettingsDep
from app.core.constants import normalize_email
from app.core.rate_limit import AsyncRateLimiter, get_client_ip
from app.core.security import extract_bearer_token, revoke_token
from app.schemas.auth import (
    AuthTokenResponse,
    LoginRequest,
    LogoutResponse,
    RegisterRequest,
    UserResponse,
)
from app.services.auth_service import login_user, register_user

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=AuthTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register_endpoint(
    payload: RegisterRequest,
    request: Request,
    session: DbSessionDep,
    settings: SettingsDep,
) -> AuthTokenResponse:
    """Create a new user account, default city-centroid address, and signed JWT."""
    client_ip = get_client_ip(request, settings.trusted_proxy_ips_set)
    register_limiter: AsyncRateLimiter = request.app.state.auth_register_ip_rate_limiter
    await register_limiter.check_or_raise_async(f"register:ip:{client_ip}")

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
    request: Request,
    session: DbSessionDep,
    settings: SettingsDep,
) -> AuthTokenResponse:
    """Authenticate an existing account with email/password and return a signed JWT."""
    client_ip = get_client_ip(request, settings.trusted_proxy_ips_set)
    ip_limiter: AsyncRateLimiter = request.app.state.auth_login_ip_rate_limiter
    acct_limiter: AsyncRateLimiter = request.app.state.auth_login_account_rate_limiter
    await ip_limiter.check_or_raise_async(f"login:ip:{client_ip}")
    await acct_limiter.check_or_raise_async(f"login:acct:{normalize_email(payload.email)}")

    user, token, expires_in = await login_user(session, payload, settings)
    return AuthTokenResponse(
        access_token=token,
        expires_in=expires_in,
        user=UserResponse.model_validate(user),
    )


@router.post(
    "/logout",
    response_model=LogoutResponse,
    status_code=status.HTTP_200_OK,
)
async def logout_endpoint(
    request: Request,
    session: DbSessionDep,
    settings: SettingsDep,
) -> LogoutResponse:
    """Revoke the caller's current Bearer JWT server-side across REST and MCP (F-08)."""
    token = extract_bearer_token(request.headers.get("authorization"))
    await revoke_token(token, session, settings)
    return LogoutResponse(logged_out=True)


@router.get(
    "/me",
    response_model=UserResponse,
    status_code=status.HTTP_200_OK,
)
async def me_endpoint(current_user: CurrentUserDep) -> UserResponse:
    """Return the live authenticated user profile."""
    return UserResponse.model_validate(current_user)
