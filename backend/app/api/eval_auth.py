"""Mandatory unauthenticated evaluator token provisioning endpoint."""

from fastapi import APIRouter, Request, status

from app.api.deps import DbSessionDep, SettingsDep
from app.core.errors import AppError
from app.core.rate_limit import SlidingWindowRateLimiter, get_client_ip
from app.schemas.eval_auth import EvalTokenRequest, EvalTokenResponse
from app.services.eval_auth_service import provision_eval_user_token

router = APIRouter(prefix="/api/eval", tags=["eval"])


@router.post(
    "/token",
    response_model=EvalTokenResponse,
    status_code=status.HTTP_200_OK,
)
async def create_eval_token_endpoint(
    payload: EvalTokenRequest,
    request: Request,
    session: DbSessionDep,
    settings: SettingsDep,
) -> EvalTokenResponse:
    """Provision a fresh isolated eval user and return a signed Bearer token.

    Intentionally unauthenticated per hackathon evaluator contract; guarded by
    explicit feature flag, bounded TTL (<= 120m), strict extra="forbid" schema,
    and per-IP rate limiting that ignores untrusted X-Forwarded-For headers.
    """
    if not settings.enable_eval_token_endpoint:
        raise AppError(
            code="ENDPOINT_DISABLED",
            message="The evaluator token endpoint is disabled.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    rate_limiter: SlidingWindowRateLimiter = request.app.state.eval_rate_limiter
    client_ip = get_client_ip(request, settings.trusted_proxy_ips_set)
    rate_limiter.check_or_raise(client_ip)

    token = await provision_eval_user_token(session, payload, settings)
    return EvalTokenResponse(token=token)
