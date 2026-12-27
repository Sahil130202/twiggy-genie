"""Wave 5 unit tests verifying ENVIRONMENT=staging enforces full hardened startup invariants."""

import secrets

import pytest

from app.core.config import Settings
from app.core.errors import AppError
from app.main import create_app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"jwt_secret": "dev-only-jwt-secret-replace-before-production-32bytes"},
        {"jwt_secret": "short"},
        {"trusted_proxy_ips": ""},
        {"trusted_proxy_ips": "0.0.0.0/0"},
        {"trusted_proxy_ips": "::/0"},
        {"rate_limit_backend": "memory", "redis_url": ""},
        {"rate_limit_redis_failure_mode": "fallback_local"},
        {"llm_provider": "mock"},
        {"metrics_bearer_token": "dev-only-weak-token"},
        {"enable_eval_token_endpoint": True, "eval_token_header_secret": ""},
    ],
)
async def test_staging_environment_rejects_insecure_misconfigurations_at_startup(
    override: dict[str, object],
) -> None:
    """ENVIRONMENT=staging enforces the exact same fail-closed startup guards as production."""
    cfg: dict[str, object] = {
        "_env_file": None,
        "environment": "staging",
        "database_url": "postgresql+asyncpg://twiggy:staging_pass@127.0.0.1:5432/twiggy_genie_staging",
        "jwt_secret": secrets.token_hex(32),
        "rate_limit_backend": "redis",
        "redis_url": "redis://:staging_redis_pass@127.0.0.1:6379/0",
        "rate_limit_redis_failure_mode": "fail_closed",
        "trusted_proxy_ips": "172.29.0.20/32",
        "llm_provider": "gemini",
        "metrics_bearer_token": secrets.token_hex(32),
        "log_level": "WARNING",
    }
    cfg.update(override)
    app = create_app(Settings(**cfg))  # type: ignore[arg-type]
    with pytest.raises(AppError) as exc_info:
        async with app.router.lifespan_context(app):
            pass
    assert exc_info.value.code == "SERVER_MISCONFIGURED", override


def test_staging_disables_public_docs_and_eval_endpoint_by_default() -> None:
    """ENVIRONMENT=staging disables /docs, /redoc, /openapi.json, and POST /api/eval/token by default."""
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="staging",
        jwt_secret=secrets.token_hex(32),
        rate_limit_backend="redis",
        redis_url="redis://:staging_redis_pass@127.0.0.1:6379/0",
        rate_limit_redis_failure_mode="fail_closed",
        trusted_proxy_ips="172.29.0.20/32",
    )
    assert s.is_staging is True
    assert s.is_production is False
    assert s.is_hardened is True
    assert s.eval_token_endpoint_enabled is False

    app = create_app(s)
    assert app.docs_url is None
    assert app.redoc_url is None
    assert app.openapi_url is None
