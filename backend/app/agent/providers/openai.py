"""OpenAI Chat Completions native tool-calling provider adapter."""

from collections.abc import Sequence
import json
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


class OpenAIProvider(LLMProvider):
    """Provider adapter targeting the OpenAI Chat Completions API with native tools."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gpt-4o-mini",
        timeout_seconds: float = 30.0,
        base_url: str = "https://api.openai.com/v1",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._model = model.strip() or "gpt-4o-mini"
        self._timeout_seconds = timeout_seconds
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client

    @property
    def provider_name(self) -> str:
        return "openai"

    @property
    def model_name(self) -> str:
        return self._model

    def convert_tools(self, tools: Sequence[ToolDeclaration]) -> list[dict[str, Any]]:
        """Convert MCP ToolDeclarations into OpenAI Chat Completions `tools` definitions."""
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": clone_tool_schema(tool.input_schema),
                },
            }
            for tool in tools
        ]

    def serialize_messages(
        self,
        *,
        system_instruction: str,
        messages: Sequence[LLMMessage],
    ) -> list[dict[str, Any]]:
        payload: list[dict[str, Any]] = [
            {"role": "system", "content": system_instruction}
        ]
        for msg in messages:
            if msg.role == "user":
                payload.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                entry: dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.content if msg.content else None,
                }
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": json.dumps(call.arguments, ensure_ascii=True),
                            },
                        }
                        for call in msg.tool_calls
                    ]
                payload.append(entry)
            elif msg.role == "tool":
                payload.append(
                    {
                        "role": "tool",
                        "tool_call_id": msg.tool_call_id or "",
                        "content": msg.content,
                    }
                )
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
                message="OpenAI API key is not configured. Set OPENAI_API_KEY.",
            )

        effective_timeout = (
            timeout_seconds if timeout_seconds is not None else self._timeout_seconds
        )
        body: dict[str, Any] = {
            "model": self._model,
            "messages": self.serialize_messages(
                system_instruction=system_instruction,
                messages=messages,
            ),
        }
        converted_tools = self.convert_tools(tools)
        if converted_tools:
            body["tools"] = converted_tools
            body["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        url = f"{self._base_url}/chat/completions"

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
                message=f"OpenAI request timed out after {effective_timeout:g}s.",
                is_timeout=True,
                secrets_to_redact=(self._api_key,),
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_PROVIDER_ERROR",
                message=f"OpenAI HTTP error: {type(exc).__name__}: {exc}",
                secrets_to_redact=(self._api_key,),
            ) from exc

        if response.status_code >= 400:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_PROVIDER_ERROR",
                message=f"OpenAI returned HTTP {response.status_code}.",
                secrets_to_redact=(self._api_key,),
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_INVALID_RESPONSE",
                message="OpenAI returned non-JSON response payload.",
                secrets_to_redact=(self._api_key,),
            ) from exc

        return self._parse_response(data)

    def _parse_response(self, data: dict[str, Any]) -> LLMResponse:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_INVALID_RESPONSE",
                message="OpenAI response contained no choices.",
                secrets_to_redact=(self._api_key,),
            )

        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        raw_content = message.get("content")
        text = raw_content.strip() if isinstance(raw_content, str) else ""

        tool_calls: list[ToolCall] = []
        raw_tool_calls = message.get("tool_calls") or []
        if isinstance(raw_tool_calls, list):
            for raw_tc in raw_tool_calls:
                if not isinstance(raw_tc, dict):
                    continue
                fn = raw_tc.get("function") if isinstance(raw_tc.get("function"), dict) else {}
                name = str(fn.get("name") or "").strip()
                if not name:
                    continue
                call_id = str(raw_tc.get("id") or f"openai_call_{uuid.uuid4().hex[:12]}")
                raw_args = fn.get("arguments", "{}")
                if isinstance(raw_args, dict):
                    args_dict = dict(raw_args)
                elif isinstance(raw_args, str):
                    try:
                        parsed = json.loads(raw_args) if raw_args.strip() else {}
                    except json.JSONDecodeError as exc:
                        raise LLMProviderError(
                            provider=self.provider_name,
                            code="LLM_INVALID_TOOL_CALL",
                            message="OpenAI returned malformed JSON tool call arguments.",
                            secrets_to_redact=(self._api_key,),
                        ) from exc
                    if not isinstance(parsed, dict):
                        raise LLMProviderError(
                            provider=self.provider_name,
                            code="LLM_INVALID_TOOL_CALL",
                            message="OpenAI returned non-object tool call arguments.",
                            secrets_to_redact=(self._api_key,),
                        )
                    args_dict = parsed
                else:
                    raise LLMProviderError(
                        provider=self.provider_name,
                        code="LLM_INVALID_TOOL_CALL",
                        message="OpenAI returned invalid tool call argument payload.",
                        secrets_to_redact=(self._api_key,),
                    )
                tool_calls.append(ToolCall(id=call_id, name=name, arguments=args_dict))

        usage_raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        usage = LLMUsage(
            input_tokens=parse_optional_token_count(usage_raw.get("prompt_tokens")),
            output_tokens=parse_optional_token_count(usage_raw.get("completion_tokens")),
        )
        finish_reason = (
            str(choice["finish_reason"])
            if choice.get("finish_reason") is not None
            else None
        )

        return LLMResponse(
            text=text,
            tool_calls=tuple(tool_calls),
            finish_reason=finish_reason,
            usage=usage,
            provider=self.provider_name,
            model=self._model,
        )
