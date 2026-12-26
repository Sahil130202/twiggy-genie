"""Provider-neutral LLM contract, typed responses, and secret redaction."""

from abc import ABC, abstractmethod
from collections.abc import Sequence
import copy
from dataclasses import dataclass, field
import re
from typing import Any, Literal

MessageRole = Literal["user", "assistant", "tool"]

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
