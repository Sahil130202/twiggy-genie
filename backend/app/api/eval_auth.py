"""Mandatory evaluator token provisioning endpoint (fail-closed in production)."""

import hmac

from fastapi import APIRouter, Request, status

from app.api.deps import DbSessionDep, SettingsDep
from app.core.errors import AppError
from app.core.rate_limit import SlidingWindowRateLimiter, get_client_ip
from app.core.security import require_eval_token_header_secret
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

    Preserves the exact unauthenticated hackathon evaluator contract in
    `evaluation`/`development`/`test` environments while failing closed in normal
    `production` mode unless explicitly opted in. Optionally enforces
    `X-Eval-Token-Secret` ONLY when `EVAL_TOKEN_HEADER_SECRET` is explicitly set.
    """
    if not settings.eval_token_endpoint_enabled:
        raise AppError(
            code="ENDPOINT_DISABLED",
            message="The evaluator token endpoint is disabled.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    rate_limiter: SlidingWindowRateLimiter = request.app.state.eval_rate_limiter
    client_ip = get_client_ip(request, settings.trusted_proxy_ips_set)
    rate_limiter.check_or_raise(client_ip)

    if settings.is_production:
        configured_secret = require_eval_token_header_secret(settings)
    else:
        configured_secret = settings.eval_token_header_secret.strip()

    if configured_secret:
        provided_secret = (request.headers.get("x-eval-token-secret") or "").strip()
        if not provided_secret or not hmac.compare_digest(
            provided_secret, configured_secret
        ):
            raise AppError(
                code="FORBIDDEN",
                message="Invalid or missing evaluator authorization header.",
                status_code=status.HTTP_403_FORBIDDEN,
            )

    token = await provision_eval_user_token(session, payload, settings)
    return EvalTokenResponse(token=token)
