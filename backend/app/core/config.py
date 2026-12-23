"""Environment-based application configuration."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    db_health_timeout_seconds: float = Field(default=2.0, gt=0.0, le=30.0)

    cors_origins: str = Field(default="http://localhost:3000")
    dataset_dir: str = Field(default_factory=_default_dataset_dir)

    # Authentication & JWT configuration (no hardcoded fallback secret)
    jwt_secret: str = Field(default="")
    jwt_algorithm: str = Field(default="HS256")
    jwt_issuer: str = Field(default="twiggy-genie")
    jwt_access_token_ttl_minutes: int = Field(default=60, ge=1, le=1440)

    # Mandatory evaluator token endpoint controls
    enable_eval_token_endpoint: bool = Field(default=True)
    eval_token_ttl_minutes: int = Field(default=120, ge=1, le=120)
    eval_token_rate_limit_requests: int = Field(default=120, ge=1, le=10000)
    eval_token_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    trusted_proxy_ips: str = Field(default="")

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
    gemini_api_key: str = Field(default="")
    gemini_model: str = Field(default="gemini-helium")
    openai_api_key: str = Field(default="")
    openai_model: str = Field(default="gpt-4o-mini")
    anthropic_api_key: str = Field(default="")
    anthropic_model: str = Field(default="claude-3-5-haiku-latest")
    llm_timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    agent_max_tool_iterations: int = Field(default=8, ge=1, le=20)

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
