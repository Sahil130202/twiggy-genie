"""Environment-driven factory for creating the configured LLM provider."""

from app.agent.providers.anthropic import AnthropicProvider
from app.agent.providers.base import LLMProvider, LLMProviderError
from app.agent.providers.e2e_mock import DeterministicE2EMockProvider
from app.agent.providers.gemini import GeminiProvider
from app.agent.providers.mock import MockLLMProvider
from app.agent.providers.openai import OpenAIProvider
from app.core.config import Settings

SUPPORTED_LLM_PROVIDERS: frozenset[str] = frozenset(
    {"gemini", "openai", "anthropic", "mock"}
)


def create_llm_provider(settings: Settings) -> LLMProvider:
    """Instantiate the configured LLM provider without hardcoding credentials."""
    provider_name = settings.llm_provider.strip().lower() or "gemini"
    if provider_name == "gemini":
        return GeminiProvider(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            retry_base_delay_seconds=settings.llm_retry_base_delay_seconds,
            retry_max_delay_seconds=settings.llm_retry_max_delay_seconds,
        )
    if provider_name == "openai":
        return OpenAIProvider(
            api_key=settings.openai_api_key,
            model=settings.openai_model,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            retry_base_delay_seconds=settings.llm_retry_base_delay_seconds,
            retry_max_delay_seconds=settings.llm_retry_max_delay_seconds,
        )
    if provider_name == "anthropic":
        return AnthropicProvider(
            api_key=settings.anthropic_api_key,
            model=settings.anthropic_model,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
            retry_base_delay_seconds=settings.llm_retry_base_delay_seconds,
            retry_max_delay_seconds=settings.llm_retry_max_delay_seconds,
        )
    if provider_name == "mock":
        if settings.is_hardened:
            raise LLMProviderError(
                provider=provider_name,
                code="LLM_UNSUPPORTED_PROVIDER",
                message="LLM_PROVIDER=mock is forbidden in staging/production.",
            )
        if settings.e2e_mock_scenario:
            return DeterministicE2EMockProvider()
        return MockLLMProvider()

    supported = ", ".join(sorted(SUPPORTED_LLM_PROVIDERS))
    raise LLMProviderError(
        provider=provider_name,
        code="LLM_UNSUPPORTED_PROVIDER",
        message=f"Unsupported LLM_PROVIDER {provider_name!r}. Supported: {supported}.",
    )
