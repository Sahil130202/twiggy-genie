"""Anthropic Messages API native tool-calling provider adapter."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
import uuid

import httpx

from app.agent.providers.base import (
    LLMMessage,
    LLMProvider,
    LLMProviderError,
    LLMResponse,
    LLMUsage,
    ToolCall,
    ToolDeclaration,
    clone_tool_schema,
    is_transient_http_status,
    is_transient_network_exception,
    parse_optional_token_count,
    parse_retry_after_seconds,
    run_with_transient_retry,
)


class _RetryableAnthropicStatus(Exception):
    def __init__(self, status_code: int, retry_after: float | None) -> None:
        super().__init__(f"Anthropic returned HTTP {status_code}")
        self.status_code = status_code
        self.retry_after = retry_after


class AnthropicProvider(LLMProvider):
    """Provider adapter targeting the Anthropic Messages API with native tool use."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "claude-3-5-haiku-latest",
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        retry_base_delay_seconds: float = 0.5,
        retry_max_delay_seconds: float = 5.0,
        max_tokens: int = 1024,
        base_url: str = "https://api.anthropic.com/v1",
        anthropic_version: str = "2023-06-01",
        http_client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api_key = api_key.strip()
        self._model = model.strip() or "claude-3-5-haiku-latest"
        self._timeout_seconds = timeout_seconds
        self._max_retries = max(0, max_retries)
        self._retry_base_delay_seconds = max(0.0, retry_base_delay_seconds)
        self._retry_max_delay_seconds = max(0.0, retry_max_delay_seconds)
        self._max_tokens = max_tokens
        self._base_url = base_url.rstrip("/")
        self._anthropic_version = anthropic_version
        self._http_client = http_client
        self._owned_http_client: httpx.AsyncClient | None = None
        self._sleep_fn = sleep_fn

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        if self._owned_http_client is None:
            self._owned_http_client = httpx.AsyncClient(timeout=self._timeout_seconds)
        return self._owned_http_client

    async def aclose(self) -> None:
        """Close the owned persistent HTTP client cleanly on shutdown (F-13)."""
        if self._owned_http_client is not None:
            client = self._owned_http_client
            self._owned_http_client = None
            await client.aclose()

    @property
    def provider_name(self) -> str:
        return "anthropic"

    @property
    def model_name(self) -> str:
        return self._model

    def convert_tools(self, tools: Sequence[ToolDeclaration]) -> list[dict[str, Any]]:
        """Convert MCP ToolDeclarations into Anthropic `tools` definitions."""
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": clone_tool_schema(tool.input_schema),
            }
            for tool in tools
        ]

    def serialize_messages(self, messages: Sequence[LLMMessage]) -> list[dict[str, Any]]:
        """Convert neutral history into Anthropic alternating user/assistant messages.

        Consecutive `tool` results are grouped into a single `user` turn containing
        `tool_result` content blocks as required by the Anthropic Messages API.
        """
        payload: list[dict[str, Any]] = []
        idx = 0
        while idx < len(messages):
            msg = messages[idx]
            if msg.role == "user":
                payload.append(
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": msg.content}],
                    }
                )
                idx += 1
            elif msg.role == "assistant":
                blocks: list[dict[str, Any]] = []
                if msg.content:
                    blocks.append({"type": "text", "text": msg.content})
                for call in msg.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": call.id,
                            "name": call.name,
                            "input": dict(call.arguments),
                        }
                    )
                if blocks:
                    payload.append({"role": "assistant", "content": blocks})
                idx += 1
            elif msg.role == "tool":
                tool_blocks: list[dict[str, Any]] = []
                while idx < len(messages) and messages[idx].role == "tool":
                    tmsg = messages[idx]
                    tool_blocks.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tmsg.tool_call_id or "",
                            "content": tmsg.content,
                            "is_error": bool(tmsg.is_error),
                        }
                    )
                    idx += 1
                payload.append({"role": "user", "content": tool_blocks})
            else:  # pragma: no cover
                idx += 1
        return payload

    async def generate(
        self,
        *,
        system_instruction: str,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDeclaration],
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        if not self._api_key and self._http_client is None:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_NOT_CONFIGURED",
                message="Anthropic API key is not configured. Set ANTHROPIC_API_KEY.",
            )

        effective_timeout = (
            timeout_seconds if timeout_seconds is not None else self._timeout_seconds
        )
        body: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "system": system_instruction,
            "messages": self.serialize_messages(messages),
        }
        converted_tools = self.convert_tools(tools)
        if converted_tools:
            body["tools"] = converted_tools

        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": self._anthropic_version,
            "Content-Type": "application/json",
        }
        url = f"{self._base_url}/messages"
        client = self._get_http_client()

        def _classify(exc: BaseException) -> tuple[bool, float | None]:
            if isinstance(exc, _RetryableAnthropicStatus):
                return True, exc.retry_after
            if is_transient_network_exception(exc):
                return True, None
            return False, None

        async def _attempt() -> httpx.Response:
            resp = await client.post(
                url,
                headers=headers,
                json=body,
                timeout=effective_timeout,
            )
            if is_transient_http_status(resp.status_code):
                raise _RetryableAnthropicStatus(
                    resp.status_code,
                    parse_retry_after_seconds(resp.headers.get("retry-after")),
                )
            return resp

        try:
            response = await run_with_transient_retry(
                _attempt,
                max_retries=self._max_retries,
                base_delay_seconds=self._retry_base_delay_seconds,
                max_delay_seconds=self._retry_max_delay_seconds,
                classify_retryable=_classify,
                sleep_fn=self._sleep_fn,
            )
        except _RetryableAnthropicStatus as exc:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_PROVIDER_ERROR",
                message=f"Anthropic returned HTTP {exc.status_code}.",
                secrets_to_redact=(self._api_key,),
            ) from exc
        except httpx.TimeoutException as exc:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_TIMEOUT",
                message=f"Anthropic request timed out after {effective_timeout:g}s.",
                is_timeout=True,
                secrets_to_redact=(self._api_key,),
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_PROVIDER_ERROR",
                message=f"Anthropic HTTP error: {type(exc).__name__}: {exc}",
                secrets_to_redact=(self._api_key,),
            ) from exc

        if response.status_code >= 400:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_PROVIDER_ERROR",
                message=f"Anthropic returned HTTP {response.status_code}.",
                secrets_to_redact=(self._api_key,),
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_INVALID_RESPONSE",
                message="Anthropic returned non-JSON response payload.",
                secrets_to_redact=(self._api_key,),
            ) from exc

        return self._parse_response(data)

    def _parse_response(self, data: dict[str, Any]) -> LLMResponse:
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_INVALID_RESPONSE",
                message="Anthropic response contained invalid content blocks.",
                secrets_to_redact=(self._api_key,),
            )

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                piece = block.get("text")
                if isinstance(piece, str) and piece:
                    text_parts.append(piece)
            elif block_type == "tool_use":
                name = str(block.get("name") or "").strip()
                if not name:
                    continue
                call_id = str(block.get("id") or f"anthropic_call_{uuid.uuid4().hex[:12]}")
                raw_input = block.get("input")
                if raw_input is None:
                    args_dict: dict[str, Any] = {}
                elif isinstance(raw_input, dict):
                    args_dict = dict(raw_input)
                else:
                    raise LLMProviderError(
                        provider=self.provider_name,
                        code="LLM_INVALID_TOOL_CALL",
                        message="Anthropic returned non-object tool_use input.",
                        secrets_to_redact=(self._api_key,),
                    )
                tool_calls.append(ToolCall(id=call_id, name=name, arguments=args_dict))

        usage_raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        usage = LLMUsage(
            input_tokens=parse_optional_token_count(usage_raw.get("input_tokens")),
            output_tokens=parse_optional_token_count(usage_raw.get("output_tokens")),
        )
        stop_reason = (
            str(data["stop_reason"]) if data.get("stop_reason") is not None else None
        )

        return LLMResponse(
            text="".join(text_parts).strip(),
            tool_calls=tuple(tool_calls),
            finish_reason=stop_reason,
            usage=usage,
            provider=self.provider_name,
            model=self._model,
        )
