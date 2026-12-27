"""Environment-based application configuration."""

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PRODUCTION_ENVIRONMENTS: frozenset[str] = frozenset({"production", "prod"})
_STAGING_ENVIRONMENTS: frozenset[str] = frozenset({"staging", "stage"})
_EVAL_DEFAULT_ENABLED_ENVIRONMENTS: frozenset[str] = frozenset(
    {"development", "dev", "test", "evaluation", "eval"}
)


def _default_dataset_dir() -> str:
    """Resolve dataset directory safely across local repo and container layouts."""
    here = Path(__file__).resolve()
    candidates = [
        Path("/app/data/twiggy_genie_v1"),
        *(parent / "data" / "twiggy_genie_v1" for parent in here.parents),
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return str(candidate)
    return str(here.parents[min(3, len(here.parents) - 1)] / "data" / "twiggy_genie_v1")


class Settings(BaseSettings):
    """Typed application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    environment: str = Field(default="development")
    log_level: str = Field(default="INFO")

    database_url: str = Field(
        default="postgresql+asyncpg://twiggy:twiggy_dev_password@localhost:5432/twiggy_genie"
    )
    test_database_url: str = Field(
        default="postgresql+asyncpg://twiggy:twiggy_dev_password@localhost:5432/twiggy_genie_test"
    )
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=20, ge=0, le=100)
    db_connect_timeout_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    db_command_timeout_seconds: float = Field(default=20.0, gt=0.0, le=300.0)
    db_statement_timeout_ms: int = Field(default=15_000, ge=100, le=300_000)
    db_lock_timeout_ms: int = Field(default=5_000, ge=100, le=60_000)
    db_idle_in_transaction_timeout_ms: int = Field(default=30_000, ge=1000, le=300_000)
    db_health_timeout_seconds: float = Field(default=2.0, gt=0.0, le=30.0)

    # Distributed rate limiting (F-09, O-2): Redis atomic Lua limiter, TLS/Sentinel & bounded local fallback
    rate_limit_backend: Literal["auto", "memory", "redis"] = Field(default="auto")
    redis_url: str = Field(default="")
    redis_password: str = Field(default="")
    redis_db: int = Field(default=0, ge=0, le=15)
    redis_socket_timeout_seconds: float = Field(default=1.5, gt=0.0, le=30.0)
    redis_connect_timeout_seconds: float = Field(default=2.0, gt=0.0, le=30.0)
    redis_tls_ca_cert: str = Field(default="")
    redis_tls_certfile: str = Field(default="")
    redis_tls_keyfile: str = Field(default="")
    redis_tls_cert_reqs: Literal["required", "optional", "none"] = Field(default="required")
    redis_sentinel_nodes: str = Field(default="")
    redis_sentinel_master_name: str = Field(default="mymaster")
    redis_sentinel_password: str = Field(default="")
    redis_memory_pressure_warn_ratio: float = Field(default=0.80, gt=0.0, le=1.0)
    rate_limit_redis_failure_mode: Literal["fail_closed", "fallback_local"] = Field(
        default="fail_closed"
    )
    rate_limit_local_max_keys: int = Field(default=10_000, ge=10, le=500_000)
    metrics_bearer_token: str = Field(default="")

    cors_origins: str = Field(default="http://localhost:3000")
    dataset_dir: str = Field(default_factory=_default_dataset_dir)

    # Authentication & JWT configuration (no hardcoded fallback secret)
    jwt_secret: str = Field(default="")
    jwt_algorithm: str = Field(default="HS256")
    jwt_issuer: str = Field(default="twiggy-genie")
    jwt_access_token_ttl_minutes: int = Field(default=60, ge=1, le=1440)

    # Authentication, chat, and order-preview abuse protection (F-07)
    auth_login_ip_rate_limit_requests: int = Field(default=30, ge=1, le=100_000)
    auth_login_account_rate_limit_requests: int = Field(default=10, ge=1, le=100_000)
    auth_login_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    auth_register_ip_rate_limit_requests: int = Field(default=20, ge=1, le=100_000)
    auth_register_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    chat_user_rate_limit_requests: int = Field(default=30, ge=1, le=100_000)
    chat_user_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    order_preview_user_rate_limit_requests: int = Field(default=30, ge=1, le=100_000)
    order_preview_user_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)

    # Mandatory evaluator token endpoint controls (fail-closed in production)
    enable_eval_token_endpoint: bool | None = Field(default=None)
    allow_eval_token_in_production: bool = Field(default=False)
    eval_token_header_secret: str = Field(default="")
    eval_token_ttl_minutes: int = Field(default=120, ge=1, le=120)
    eval_token_rate_limit_requests: int = Field(default=120, ge=1, le=10000)
    eval_token_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    trusted_proxy_ips: str = Field(default="")
    trusted_proxy_platform: Literal["", "vercel"] = Field(default="")

    # Commerce & safety guardrail thresholds
    confirmation_ttl_seconds: int = Field(default=300, ge=1, le=3600)
    high_value_threshold_inr: int = Field(default=2000, gt=0, le=10_000_000)

    # Deterministic order lifecycle simulator offsets (seconds after placed_at)
    order_stage_accepted_sec: int = Field(default=15, ge=1, le=86400)
    order_stage_preparing_sec: int = Field(default=30, ge=1, le=86400)
    order_stage_ofd_sec: int = Field(default=60, ge=1, le=86400)
    order_stage_delivered_sec: int = Field(default=90, ge=1, le=86400)

    # Remote MCP Streamable HTTP server security limits
    mcp_max_body_bytes: int = Field(default=65536, ge=1024, le=1_048_576)
    mcp_rate_limit_requests: int = Field(default=300, ge=1, le=100_000)
    mcp_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)

    # Genie AI agent & configurable LLM providers (Gemini default)
    llm_provider: str = Field(default="gemini")
    e2e_mock_scenario: bool = Field(default=False)
    gemini_api_key: str = Field(default="")
    gemini_model: str = Field(default="gemini-3.5-flash-lite")
    openai_api_key: str = Field(default="")
    openai_model: str = Field(default="gpt-4o-mini")
    anthropic_api_key: str = Field(default="")
    anthropic_model: str = Field(default="claude-3-5-haiku-latest")
    llm_timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_retry_base_delay_seconds: float = Field(default=0.5, ge=0.0, le=10.0)
    llm_retry_max_delay_seconds: float = Field(default=5.0, ge=0.0, le=30.0)
    sse_heartbeat_interval_seconds: float = Field(default=15.0, gt=0.0, le=120.0)
    agent_max_tool_iterations: int = Field(default=8, ge=1, le=20)

    @field_validator("enable_eval_token_endpoint", mode="before")
    @classmethod
    def _empty_eval_flag_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip() == "":
            return None
        return value

    @property
    def normalized_environment(self) -> str:
        return self.environment.strip().lower()

    @property
    def is_production(self) -> bool:
        return self.normalized_environment in _PRODUCTION_ENVIRONMENTS

    @property
    def is_staging(self) -> bool:
        return self.normalized_environment in _STAGING_ENVIRONMENTS

    @property
    def is_hardened(self) -> bool:
        """True for both staging and production: enforces strict secrets, Redis fail-closed, no mock LLM, no public docs."""
        return self.is_production or self.is_staging

    @property
    def effective_rate_limit_backend(self) -> Literal["memory", "redis"]:
        if self.rate_limit_backend == "redis":
            return "redis"
        if self.rate_limit_backend == "memory":
            return "memory"
        if self.redis_url.strip() or self.redis_sentinel_nodes.strip():
            return "redis"
        return "memory"

    @property
    def redis_sentinel_node_list(self) -> list[tuple[str, int]]:
        nodes: list[tuple[str, int]] = []
        for entry in self.redis_sentinel_nodes.split(","):
            cleaned = entry.strip()
            if not cleaned:
                continue
            if ":" in cleaned:
                host, port_str = cleaned.rsplit(":", 1)
                nodes.append((host.strip(), int(port_str.strip())))
            else:
                nodes.append((cleaned, 26379))
        return nodes

    @property
    def eval_token_endpoint_enabled(self) -> bool:
        """Fail-closed gate for POST /api/eval/token.

        - In `production`/`prod`: disabled by default even if ENABLE_EVAL_TOKEN_ENDPOINT=true
          was copied from a dev template; requires explicit dual opt-in
          (`ENABLE_EVAL_TOKEN_ENDPOINT=true` AND `ALLOW_EVAL_TOKEN_IN_PRODUCTION=true`).
        - In `evaluation`/`eval`/`development`/`dev`/`test`: enabled by default unless
          explicitly disabled with `ENABLE_EVAL_TOKEN_ENDPOINT=false`.
        - In any other environment (e.g., staging): disabled unless explicitly set true.
        """
        if self.is_production:
            return bool(
                self.enable_eval_token_endpoint is True
                and self.allow_eval_token_in_production
            )
        if self.enable_eval_token_endpoint is not None:
            return self.enable_eval_token_endpoint
        return self.normalized_environment in _EVAL_DEFAULT_ENABLED_ENVIRONMENTS

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def trusted_proxy_ips_set(self) -> frozenset[str]:
        return frozenset(
            ip.strip() for ip in self.trusted_proxy_ips.split(",") if ip.strip()
        )

    @property
    def dataset_path(self) -> Path:
        return Path(self.dataset_dir).resolve()


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
