"""Anthropic Messages API native tool-calling provider adapter."""

from collections.abc import Sequence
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
    parse_optional_token_count,
)


class AnthropicProvider(LLMProvider):
    """Provider adapter targeting the Anthropic Messages API with native tool use."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "claude-3-5-haiku-latest",
        timeout_seconds: float = 30.0,
        max_tokens: int = 1024,
        base_url: str = "https://api.anthropic.com/v1",
        anthropic_version: str = "2023-06-01",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._model = model.strip() or "claude-3-5-haiku-latest"
        self._timeout_seconds = timeout_seconds
        self._max_tokens = max_tokens
        self._base_url = base_url.rstrip("/")
        self._anthropic_version = anthropic_version
        self._http_client = http_client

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

        try:
            if self._http_client is not None:
                response = await self._http_client.post(
                    url,
                    headers=headers,
                    json=body,
                    timeout=effective_timeout,
                )
            else:
                async with httpx.AsyncClient(timeout=effective_timeout) as client:
                    response = await client.post(url, headers=headers, json=body)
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
