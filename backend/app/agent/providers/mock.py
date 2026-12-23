"""Deterministic MockLLMProvider for offline automated tests (zero network calls)."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from app.agent.providers.base import (
    LLMMessage,
    LLMProvider,
    LLMProviderError,
    LLMResponse,
    LLMUsage,
    ToolDeclaration,
    clone_tool_schema,
)


@dataclass(frozen=True, slots=True)
class MockCallRecord:
    """Recorded invocation passed into MockLLMProvider for test assertions."""

    system_instruction: str
    messages: tuple[LLMMessage, ...]
    tools: tuple[ToolDeclaration, ...]
    converted_tools: list[dict[str, Any]]
    timeout_seconds: float | None


MockScriptStep = (
    LLMResponse
    | BaseException
    | Callable[[MockCallRecord], LLMResponse]
)


class MockLLMProvider(LLMProvider):
    """Deterministic scripted LLM provider for unit, integration, and security tests."""

    def __init__(
        self,
        responses: Sequence[MockScriptStep] = (),
        *,
        model: str = "mock-genie-v1",
        fallback_text: str = "I am ready to help with your food order.",
    ) -> None:
        self._queue: list[MockScriptStep] = list(responses)
        self._model = model
        self._fallback_text = fallback_text
        self.calls: list[MockCallRecord] = []

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def model_name(self) -> str:
        return self._model

    def enqueue(self, *steps: MockScriptStep) -> None:
        """Append additional scripted responses or exceptions for subsequent calls."""
        self._queue.extend(steps)

    def convert_tools(self, tools: Sequence[ToolDeclaration]) -> list[dict[str, Any]]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": clone_tool_schema(tool.input_schema),
            }
            for tool in tools
        ]

    async def generate(
        self,
        *,
        system_instruction: str,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDeclaration],
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        converted = self.convert_tools(tools)
        record = MockCallRecord(
            system_instruction=system_instruction,
            messages=tuple(messages),
            tools=tuple(tools),
            converted_tools=converted,
            timeout_seconds=timeout_seconds,
        )
        self.calls.append(record)

        if not self._queue:
            return LLMResponse(
                text=self._fallback_text,
                tool_calls=(),
                finish_reason="stop",
                usage=LLMUsage(input_tokens=None, output_tokens=None),
                provider=self.provider_name,
                model=self._model,
            )

        step = self._queue.pop(0)
        if isinstance(step, BaseException):
            if isinstance(step, LLMProviderError):
                raise step
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_PROVIDER_ERROR",
                message=str(step),
            ) from step

        if callable(step):
            result = step(record)
        else:
            result = step

        return LLMResponse(
            text=result.text,
            tool_calls=result.tool_calls,
            finish_reason=result.finish_reason,
            usage=result.usage,
            provider=result.provider or self.provider_name,
            model=result.model or self._model,
        )
