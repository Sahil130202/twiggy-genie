"""Google Gemini LLM provider adapter using the official `google-genai` Interactions API."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
import uuid

from google import genai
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


def _step_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _extract_gemini_error_status(exc: BaseException) -> tuple[int | None, float | None]:
    """Extract HTTP status code and optional Retry-After from Gemini SDK or HTTP errors."""
    status_code: int | None = None
    retry_after: float | None = None

    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            status_code = val
            break

    response = getattr(exc, "response", None)
    if response is not None:
        if status_code is None:
            resp_status = getattr(response, "status_code", None)
            if isinstance(resp_status, int):
                status_code = resp_status
        headers = getattr(response, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            retry_after = parse_retry_after_seconds(headers.get("retry-after"))

    return status_code, retry_after


class GeminiProvider(LLMProvider):
    """Default Twiggy Genie runtime provider backed by `google-genai` Interactions API."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        retry_base_delay_seconds: float = 0.5,
        retry_max_delay_seconds: float = 5.0,
        client: Any | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api_key = api_key.strip()
        self._model = model.strip() or "gemini-3.5-flash-lite"
        self._timeout_seconds = timeout_seconds
        self._max_retries = max(0, max_retries)
        self._retry_base_delay_seconds = max(0.0, retry_base_delay_seconds)
        self._retry_max_delay_seconds = max(0.0, retry_max_delay_seconds)
        self._client = client
        self._owns_client = client is None
        self._sleep_fn = sleep_fn

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_name(self) -> str:
        return self._model

    def convert_tools(self, tools: Sequence[ToolDeclaration]) -> list[dict[str, Any]]:
        """Convert MCP ToolDeclarations to Gemini Interactions `function` tool dicts."""
        return [
            {
                "type": "function",
                "name": tool.name,
                "description": tool.description,
                "parameters": clone_tool_schema(tool.input_schema),
            }
            for tool in tools
        ]

    def serialize_messages(self, messages: Sequence[LLMMessage]) -> list[dict[str, Any]]:
        """Convert provider-neutral messages into Gemini Interactions step dicts."""
        steps: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "user":
                steps.append(
                    {
                        "type": "user_input",
                        "content": [{"type": "text", "text": msg.content}],
                    }
                )
            elif msg.role == "assistant":
                if msg.content:
                    steps.append(
                        {
                            "type": "model_output",
                            "content": [{"type": "text", "text": msg.content}],
                        }
                    )
                emitted_signatures: set[str] = set()
                for call in msg.tool_calls:
                    if call.thought_signature and call.thought_signature not in emitted_signatures:
                        steps.append(
                            {
                                "type": "thought",
                                "signature": call.thought_signature,
                            }
                        )
                        emitted_signatures.add(call.thought_signature)
                    steps.append(
                        {
                            "type": "function_call",
                            "id": call.id,
                            "name": call.name,
                            "arguments": dict(call.arguments),
                        }
                    )
            elif msg.role == "tool":
                steps.append(
                    {
                        "type": "function_result",
                        "call_id": msg.tool_call_id or "",
                        "name": msg.tool_name or "",
                        "result": msg.content,
                        "is_error": bool(msg.is_error),
                    }
                )
        return steps

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not self._api_key:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_NOT_CONFIGURED",
                message="Gemini API key is not configured. Set GEMINI_API_KEY.",
            )
        self._client = genai.Client(api_key=self._api_key)
        self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        """Close the owned google-genai async/sync client cleanly on shutdown (F-13)."""
        if not self._owns_client or self._client is None:
            return
        client = self._client
        self._client = None
        aio_client = getattr(client, "aio", None)
        if aio_client is not None and hasattr(aio_client, "aclose"):
            try:
                await aio_client.aclose()
            except Exception:
                pass
        if hasattr(client, "close"):
            try:
                client.close()
            except Exception:
                pass

    async def generate(
        self,
        *,
        system_instruction: str,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDeclaration],
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        client = self._get_client()
        effective_timeout = (
            timeout_seconds if timeout_seconds is not None else self._timeout_seconds
        )
        steps_payload = self.serialize_messages(messages)
        tools_payload = self.convert_tools(tools)

        kwargs: dict[str, Any] = {
            "model": self._model,
            "system_instruction": system_instruction,
            "input": steps_payload,
            "store": False,
            "timeout": effective_timeout,
        }
        if tools_payload:
            kwargs["tools"] = tools_payload

        def _classify(exc: BaseException) -> tuple[bool, float | None]:
            if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
                return False, None
            if isinstance(exc, LLMProviderError):
                return False, None
            if is_transient_network_exception(exc):
                return True, None
            status_code, retry_after = _extract_gemini_error_status(exc)
            if is_transient_http_status(status_code):
                return True, retry_after
            return False, None

        async def _attempt() -> Any:
            return await asyncio.wait_for(
                client.aio.interactions.create(**kwargs),
                timeout=effective_timeout + 1.0,
            )

        try:
            interaction = await run_with_transient_retry(
                _attempt,
                max_retries=self._max_retries,
                base_delay_seconds=self._retry_base_delay_seconds,
                max_delay_seconds=self._retry_max_delay_seconds,
                classify_retryable=_classify,
                sleep_fn=self._sleep_fn,
            )
        except (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_TIMEOUT",
                message=f"Gemini request timed out after {effective_timeout:g}s.",
                is_timeout=True,
                secrets_to_redact=(self._api_key,),
            ) from exc
        except LLMProviderError:
            raise
        except Exception as exc:
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_PROVIDER_ERROR",
                message=f"Gemini provider error: {type(exc).__name__}: {exc}",
                secrets_to_redact=(self._api_key,),
            ) from exc

        return self._parse_interaction(interaction)

    def _parse_interaction(self, interaction: Any) -> LLMResponse:
        raw_steps = _step_attr(interaction, "steps") or []
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        last_thought_signature: str | None = None

        for step in raw_steps:
            step_type = _step_attr(step, "type")
            if step_type == "thought":
                sig = _step_attr(step, "signature")
                if isinstance(sig, str) and sig:
                    last_thought_signature = sig
            elif step_type == "function_call":
                call_id = str(_step_attr(step, "id") or f"gemini_call_{uuid.uuid4().hex[:12]}")
                call_name = str(_step_attr(step, "name") or "").strip()
                raw_args = _step_attr(step, "arguments")
                if raw_args is None:
                    args_dict: dict[str, Any] = {}
                elif isinstance(raw_args, dict):
                    args_dict = dict(raw_args)
                else:
                    raise LLMProviderError(
                        provider=self.provider_name,
                        code="LLM_INVALID_TOOL_CALL",
                        message="Gemini returned non-object function call arguments.",
                        secrets_to_redact=(self._api_key,),
                    )
                if call_name:
                    tool_calls.append(
                        ToolCall(
                            id=call_id,
                            name=call_name,
                            arguments=args_dict,
                            thought_signature=last_thought_signature,
                        )
                    )
            elif step_type == "model_output":
                content_items = _step_attr(step, "content") or []
                for item in content_items:
                    if _step_attr(item, "type") == "text":
                        part_text = _step_attr(item, "text")
                        if isinstance(part_text, str) and part_text:
                            text_parts.append(part_text)

        text = "".join(text_parts).strip()
        if not text:
            output_text = _step_attr(interaction, "output_text")
            if isinstance(output_text, str):
                text = output_text.strip()

        usage_obj = _step_attr(interaction, "usage")
        usage = LLMUsage(
            input_tokens=parse_optional_token_count(
                _step_attr(usage_obj, "total_input_tokens") if usage_obj is not None else None
            ),
            output_tokens=parse_optional_token_count(
                _step_attr(usage_obj, "total_output_tokens") if usage_obj is not None else None
            ),
        )

        raw_status = _step_attr(interaction, "status")
        finish_reason = str(raw_status) if raw_status is not None else None
        if finish_reason == "failed":
            raise LLMProviderError(
                provider=self.provider_name,
                code="LLM_PROVIDER_ERROR",
                message="Gemini interaction finished with status 'failed'.",
                secrets_to_redact=(self._api_key,),
            )

        return LLMResponse(
            text=text,
            tool_calls=tuple(tool_calls),
            finish_reason=finish_reason,
            usage=usage,
            provider=self.provider_name,
            model=self._model,
        )
