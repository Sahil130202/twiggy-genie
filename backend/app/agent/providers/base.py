"""Provider-neutral LLM contract, typed responses, transient retry, and secret redaction."""

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Awaitable, Callable, Sequence
import copy
from dataclasses import dataclass, field
import random
import re
from typing import Any, Literal, TypeVar

import httpx

MessageRole = Literal["user", "assistant", "tool"]
_T = TypeVar("_T")

TRANSIENT_HTTP_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{16,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-)?[0-9A-Za-z\-_]{12,}\b"),
    re.compile(r"\beyJ[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\b"),
)


def redact_secrets(text: str, secrets: Sequence[str] = ()) -> str:
    """Scrub explicit secret values and common API key/JWT patterns from text."""
    redacted = text
    for secret in secrets:
        cleaned = secret.strip()
        if cleaned and len(cleaned) >= 4:
            redacted = redacted.replace(cleaned, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def clone_tool_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy an MCP JSON Schema without mutating the source descriptor."""
    copied = copy.deepcopy(schema) if isinstance(schema, dict) else {}
    copied.setdefault("type", "object")
    copied.setdefault("properties", {})
    copied.setdefault("additionalProperties", False)
    return copied


def parse_optional_token_count(value: Any) -> int | None:
    """Return an authoritative non-negative int token count, or None if unavailable."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def is_transient_http_status(status_code: int | None) -> bool:
    """Return True only for retryable provider HTTP status codes (429 and 5xx)."""
    return status_code in TRANSIENT_HTTP_STATUS_CODES


def parse_retry_after_seconds(raw_value: str | None) -> float | None:
    """Parse numeric Retry-After header seconds, ignoring invalid/non-positive values."""
    if not raw_value:
        return None
    try:
        parsed = float(raw_value.strip())
    except ValueError:
        return None
    if parsed <= 0:
        return None
    return parsed


def compute_backoff_delay_seconds(
    attempt: int,
    *,
    base_delay_seconds: float,
    max_delay_seconds: float,
    retry_after_seconds: float | None = None,
) -> float:
    """Compute bounded exponential backoff with full/half jitter (capped at max_delay)."""
    if retry_after_seconds is not None and retry_after_seconds > 0:
        return min(max_delay_seconds, retry_after_seconds)
    if base_delay_seconds <= 0 or max_delay_seconds <= 0:
        return 0.0
    ceiling = min(max_delay_seconds, base_delay_seconds * (2**attempt))
    return ceiling * random.uniform(0.5, 1.0)


def is_transient_network_exception(exc: BaseException) -> bool:
    """Return True for transient network transport errors (excluding full request timeouts)."""
    if isinstance(exc, (httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)):
        return False
    return isinstance(
        exc,
        (
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.RemoteProtocolError,
            httpx.PoolTimeout,
            ConnectionError,
            OSError,
        ),
    )


async def run_with_transient_retry(
    operation: Callable[[], Awaitable[_T]],
    *,
    max_retries: int,
    base_delay_seconds: float,
    max_delay_seconds: float,
    classify_retryable: Callable[[BaseException], tuple[bool, float | None]],
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> _T:
    """Execute a read-only LLM generation call with bounded jittered exponential backoff.

    Never used for MCP mutations or order placement. Propagates CancelledError
    and non-transient errors immediately without retrying.
    """
    attempt = 0
    while True:
        try:
            return await operation()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            should_retry, retry_after = classify_retryable(exc)
            if not should_retry or attempt >= max_retries:
                raise
            delay = compute_backoff_delay_seconds(
                attempt,
                base_delay_seconds=base_delay_seconds,
                max_delay_seconds=max_delay_seconds,
                retry_after_seconds=retry_after,
            )
            attempt += 1
            if delay > 0:
                await sleep_fn(delay)


@dataclass(frozen=True, slots=True)
class ToolDeclaration:
    """Provider-neutral tool declaration derived directly from MCP `tools/list`."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolCall:
    """Single native tool call emitted by an LLM provider."""

    id: str
    name: str
    arguments: dict[str, Any]
    thought_signature: str | None = None


@dataclass(frozen=True, slots=True)
class LLMMessage:
    """Provider-neutral turn entry for multi-turn conversation + tool continuation."""

    role: MessageRole
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    tool_name: str | None = None
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class LLMUsage:
    """Exact provider-reported token usage. Never estimated when missing."""

    input_tokens: int | None = None
    output_tokens: int | None = None

    @property
    def is_available(self) -> bool:
        return self.input_tokens is not None or self.output_tokens is not None


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """Common typed response returned by every LLM provider adapter."""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str | None = None
    usage: LLMUsage = field(default_factory=LLMUsage)
    provider: str = ""
    model: str = ""


class LLMProviderError(Exception):
    """Safe, secret-redacted exception raised when an LLM provider fails."""

    def __init__(
        self,
        *,
        provider: str,
        message: str,
        code: str = "LLM_PROVIDER_ERROR",
        is_timeout: bool = False,
        secrets_to_redact: Sequence[str] = (),
    ) -> None:
        safe_message = redact_secrets(message, secrets=secrets_to_redact)
        super().__init__(safe_message)
        self.provider = provider
        self.code = code
        self.message = safe_message
        self.is_timeout = is_timeout


class LLMProvider(ABC):
    """Abstract base class for configurable native tool-calling LLM providers."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Canonical lowercase provider identifier (e.g., gemini, openai, anthropic, mock)."""

    @property
    @abstractmethod
    def model_name(self) -> str:
        """Configured model identifier reported alongside usage and responses."""

    @abstractmethod
    def convert_tools(self, tools: Sequence[ToolDeclaration]) -> list[dict[str, Any]]:
        """Convert discovered MCP tool declarations into this provider's native tool schema."""

    @abstractmethod
    async def generate(
        self,
        *,
        system_instruction: str,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDeclaration],
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        """Invoke the LLM for one step (returning text and/or native tool calls)."""

    async def aclose(self) -> None:
        """Release any owned underlying HTTP/SDK client resources cleanly."""
        return None
