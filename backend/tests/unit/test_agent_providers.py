"""Unit tests for LLM provider abstraction, schema conversion, and adapters (M4A)."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.agent.providers import (
    AnthropicProvider,
    GeminiProvider,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMUsage,
    MockLLMProvider,
    OpenAIProvider,
    ToolCall,
    ToolDeclaration,
    create_llm_provider,
)
from app.core.config import Settings
from app.mcp_server.server import REQUIRED_MCP_TOOL_NAMES, _build_mcp_tool_definitions


def _live_mcp_tool_declarations() -> list[ToolDeclaration]:
    """Build ToolDeclarations directly from the authoritative M3 MCP tool definitions."""
    return [
        ToolDeclaration(
            name=tool.name,
            description=tool.description or "",
            input_schema=dict(tool.inputSchema),
        )
        for tool in _build_mcp_tool_definitions()
    ]


class _FakeGeminiInteractionsResource:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return await self._handler(kwargs)


def _fake_gemini_client(handler: Any) -> tuple[Any, _FakeGeminiInteractionsResource]:
    resource = _FakeGeminiInteractionsResource(handler)
    client = SimpleNamespace(aio=SimpleNamespace(interactions=resource))
    return client, resource


def test_schema_conversion_for_all_eight_mcp_tools_across_providers() -> None:
    """Every provider adapter converts the exact 8 MCP tool schemas without drift."""
    declarations = _live_mcp_tool_declarations()
    assert tuple(t.name for t in declarations) == REQUIRED_MCP_TOOL_NAMES

    gemini_tools = GeminiProvider(api_key="test-key").convert_tools(declarations)
    assert len(gemini_tools) == 8
    for item in gemini_tools:
        assert item["type"] == "function"
        assert item["parameters"]["additionalProperties"] is False
        assert "user_id" not in item["parameters"].get("properties", {})

    openai_tools = OpenAIProvider(api_key="test-key").convert_tools(declarations)
    assert len(openai_tools) == 8
    for item in openai_tools:
        assert item["type"] == "function"
        assert item["function"]["parameters"]["additionalProperties"] is False
        assert "user_id" not in item["function"]["parameters"].get("properties", {})

    anthropic_tools = AnthropicProvider(api_key="test-key").convert_tools(declarations)
    assert len(anthropic_tools) == 8
    for item in anthropic_tools:
        assert item["input_schema"]["additionalProperties"] is False
        assert "user_id" not in item["input_schema"].get("properties", {})


async def test_gemini_provider_text_tool_calls_usage_and_none_usage() -> None:
    """GeminiProvider parses text, multi-tool calls, exact usage, and None usage."""
    declarations = _live_mcp_tool_declarations()
    responses = [
        SimpleNamespace(
            status="requires_action",
            output_text=None,
            steps=[
                SimpleNamespace(
                    type="function_call",
                    id="fc_1",
                    name="search_restaurants",
                    arguments={"city": "Bengaluru", "only_open": True},
                ),
                SimpleNamespace(
                    type="function_call",
                    id="fc_2",
                    name="view_cart",
                    arguments={},
                ),
            ],
            usage=SimpleNamespace(total_input_tokens=142, total_output_tokens=38),
        ),
        SimpleNamespace(
            status="completed",
            output_text="Found 5 open restaurants in Bengaluru.",
            steps=[
                SimpleNamespace(
                    type="model_output",
                    content=[
                        SimpleNamespace(
                            type="text",
                            text="Found 5 open restaurants in Bengaluru.",
                        )
                    ],
                )
            ],
            usage=None,  # Provider omitted usage -> must remain None, never estimated!
        ),
    ]

    async def _handler(_kwargs: dict[str, Any]) -> Any:
        return responses.pop(0)

    client, resource = _fake_gemini_client(_handler)
    provider = GeminiProvider(api_key="AIzaSyFakeSecretValue123456", client=client)
    assert provider.provider_name == "gemini"
    assert provider.model_name == "gemini-3.5-flash-lite"

    resp1 = await provider.generate(
        system_instruction="Be safe.",
        messages=[LLMMessage(role="user", content="Find food in Bengaluru")],
        tools=declarations,
    )
    assert len(resp1.tool_calls) == 2
    assert resp1.tool_calls[0].name == "search_restaurants"
    assert resp1.tool_calls[1].name == "view_cart"
    assert resp1.usage == LLMUsage(input_tokens=142, output_tokens=38)
    assert resp1.finish_reason == "requires_action"
    assert resource.calls[0]["store"] is False
    assert resource.calls[0]["model"] == "gemini-3.5-flash-lite"

    resp2 = await provider.generate(
        system_instruction="Be safe.",
        messages=[
            LLMMessage(role="user", content="Find food in Bengaluru"),
            LLMMessage(role="assistant", tool_calls=resp1.tool_calls),
            LLMMessage(
                role="tool",
                tool_call_id="fc_1",
                tool_name="search_restaurants",
                content='{"restaurants": []}',
            ),
            LLMMessage(
                role="tool",
                tool_call_id="fc_2",
                tool_name="view_cart",
                content='{"items": []}',
            ),
        ],
        tools=declarations,
    )
    assert resp2.text == "Found 5 open restaurants in Bengaluru."
    assert resp2.tool_calls == ()
    assert resp2.usage.input_tokens is None
    assert resp2.usage.output_tokens is None
    assert resp2.usage.is_available is False
    sent_steps = resource.calls[1]["input"]
    assert [s["type"] for s in sent_steps] == [
        "user_input",
        "function_call",
        "function_call",
        "function_result",
        "function_result",
    ]


async def test_gemini_provider_timeout_and_secret_redaction() -> None:
    """GeminiProvider enforces timeouts and redacts API keys from errors."""
    secret = "AIzaSyVerySecretGeminiKey987654321"

    async def _slow(_kwargs: dict[str, Any]) -> Any:
        await asyncio.sleep(2.0)

    client_slow, _ = _fake_gemini_client(_slow)
    slow_provider = GeminiProvider(
        api_key=secret, timeout_seconds=0.05, client=client_slow
    )
    with pytest.raises(LLMProviderError) as exc_info:
        await slow_provider.generate(
            system_instruction="sys",
            messages=[LLMMessage(role="user", content="hi")],
            tools=[],
            timeout_seconds=0.05,
        )
    assert exc_info.value.code == "LLM_TIMEOUT"
    assert exc_info.value.is_timeout is True
    assert secret not in exc_info.value.message

    async def _failing(_kwargs: dict[str, Any]) -> Any:
        raise RuntimeError(f"Auth failed for key {secret}")

    client_fail, _ = _fake_gemini_client(_failing)
    fail_provider = GeminiProvider(api_key=secret, client=client_fail)
    with pytest.raises(LLMProviderError) as fail_exc:
        await fail_provider.generate(
            system_instruction="sys",
            messages=[LLMMessage(role="user", content="hi")],
            tools=[],
        )
    assert fail_exc.value.code == "LLM_PROVIDER_ERROR"
    assert secret not in fail_exc.value.message
    assert "[REDACTED]" in fail_exc.value.message


async def test_openai_provider_tool_calls_usage_and_errors() -> None:
    """OpenAIProvider supports multi-tool calls, missing usage -> None, and key redaction."""
    secret = "sk-proj-OpenAISuperSecret999888777"
    captured_bodies: list[dict[str, Any]] = []
    call_idx = 0

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        captured_bodies.append(json.loads(request.content.decode("utf-8")))
        if call_idx == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_oa_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_menu",
                                            "arguments": '{"restaurant_id":"R001"}',
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 210, "completion_tokens": 24},
                },
            )
        if call_idx == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "Here is the R001 menu.",
                            },
                        }
                    ]
                },
            )
        return httpx.Response(401, json={"error": {"message": f"Invalid key {secret}"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_transport)) as hc:
        provider = OpenAIProvider(api_key=secret, model="gpt-4o-mini", http_client=hc)
        resp1 = await provider.generate(
            system_instruction="System prompt",
            messages=[LLMMessage(role="user", content="Show menu for R001")],
            tools=_live_mcp_tool_declarations(),
        )
        assert len(resp1.tool_calls) == 1
        assert resp1.tool_calls[0] == ToolCall(
            id="call_oa_1",
            name="get_menu",
            arguments={"restaurant_id": "R001"},
        )
        assert resp1.usage == LLMUsage(input_tokens=210, output_tokens=24)

        resp2 = await provider.generate(
            system_instruction="System prompt",
            messages=[
                LLMMessage(role="user", content="Show menu for R001"),
                LLMMessage(role="assistant", tool_calls=resp1.tool_calls),
                LLMMessage(
                    role="tool",
                    tool_call_id="call_oa_1",
                    tool_name="get_menu",
                    content='{"dishes": []}',
                ),
            ],
            tools=_live_mcp_tool_declarations(),
        )
        assert resp2.text == "Here is the R001 menu."
        assert resp2.usage == LLMUsage(input_tokens=None, output_tokens=None)
        assert captured_bodies[1]["messages"][-1]["role"] == "tool"

        with pytest.raises(LLMProviderError) as err:
            await provider.generate(
                system_instruction="sys",
                messages=[LLMMessage(role="user", content="fail")],
                tools=[],
            )
        assert secret not in err.value.message
        assert "HTTP 401" in err.value.message


async def test_anthropic_provider_groups_tool_results_and_handles_usage() -> None:
    """AnthropicProvider groups consecutive tool results, parses tool_use, and handles missing usage."""
    secret = "sk-ant-AnthropicSuperSecret111222"
    captured_bodies: list[dict[str, Any]] = []
    call_idx = 0

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        captured_bodies.append(json.loads(request.content.decode("utf-8")))
        if call_idx == 1:
            return httpx.Response(
                200,
                json={
                    "stop_reason": "tool_use",
                    "content": [
                        {"type": "text", "text": "Checking restaurants and cart."},
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "search_restaurants",
                            "input": {"city": "Pune"},
                        },
                        {
                            "type": "tool_use",
                            "id": "toolu_2",
                            "name": "view_cart",
                            "input": {},
                        },
                    ],
                    "usage": {"input_tokens": 310, "output_tokens": 55},
                },
            )
        return httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "All checked."}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_transport)) as hc:
        provider = AnthropicProvider(api_key=secret, http_client=hc)
        resp1 = await provider.generate(
            system_instruction="Sys",
            messages=[LLMMessage(role="user", content="Check Pune")],
            tools=_live_mcp_tool_declarations(),
        )
        assert len(resp1.tool_calls) == 2
        assert resp1.usage == LLMUsage(input_tokens=310, output_tokens=55)

        resp2 = await provider.generate(
            system_instruction="Sys",
            messages=[
                LLMMessage(role="user", content="Check Pune"),
                LLMMessage(
                    role="assistant",
                    content=resp1.text,
                    tool_calls=resp1.tool_calls,
                ),
                LLMMessage(
                    role="tool",
                    tool_call_id="toolu_1",
                    tool_name="search_restaurants",
                    content="{}",
                ),
                LLMMessage(
                    role="tool",
                    tool_call_id="toolu_2",
                    tool_name="view_cart",
                    content="{}",
                ),
            ],
            tools=_live_mcp_tool_declarations(),
        )
        assert resp2.text == "All checked."
        assert resp2.usage == LLMUsage(input_tokens=None, output_tokens=None)
        # Consecutive tool messages must be grouped into a single Anthropic `user` message!
        last_msg = captured_bodies[1]["messages"][-1]
        assert last_msg["role"] == "user"
        assert len(last_msg["content"]) == 2
        assert all(block["type"] == "tool_result" for block in last_msg["content"])


async def test_gemini_provider_preserves_thought_signature_across_multi_turn_tool_calls() -> None:
    """GeminiProvider captures `thought` signatures and re-emits them before `function_call` steps."""
    declarations = _live_mcp_tool_declarations()
    responses = [
        SimpleNamespace(
            status="requires_action",
            output_text=None,
            steps=[
                SimpleNamespace(type="thought", signature="sig_turn_1"),
                SimpleNamespace(
                    type="function_call",
                    id="fc_a",
                    name="search_restaurants",
                    arguments={"city": "Bengaluru"},
                ),
                SimpleNamespace(
                    type="function_call",
                    id="fc_b",
                    name="view_cart",
                    arguments={},
                ),
            ],
            usage=SimpleNamespace(total_input_tokens=100, total_output_tokens=20),
        ),
        SimpleNamespace(
            status="requires_action",
            output_text=None,
            steps=[
                SimpleNamespace(type="thought", signature="sig_turn_2"),
                SimpleNamespace(
                    type="function_call",
                    id="fc_c",
                    name="get_menu",
                    arguments={"restaurant_id": "R085"},
                ),
            ],
            usage=SimpleNamespace(total_input_tokens=250, total_output_tokens=18),
        ),
        SimpleNamespace(
            status="completed",
            output_text="Found Sweet Corner 85 menu.",
            steps=[
                SimpleNamespace(
                    type="model_output",
                    content=[SimpleNamespace(type="text", text="Found Sweet Corner 85 menu.")],
                )
            ],
            usage=SimpleNamespace(total_input_tokens=400, total_output_tokens=12),
        ),
    ]

    async def _handler(_kwargs: dict[str, Any]) -> Any:
        return responses.pop(0)

    client, resource = _fake_gemini_client(_handler)
    provider = GeminiProvider(api_key="test-key", model="gemini-3.5-flash-lite", client=client)

    history: list[LLMMessage] = [LLMMessage(role="user", content="Find spicy veg food")]

    r1 = await provider.generate(system_instruction="sys", messages=history, tools=declarations)
    assert len(r1.tool_calls) == 2
    assert r1.tool_calls[0].thought_signature == "sig_turn_1"
    assert r1.tool_calls[1].thought_signature == "sig_turn_1"

    history.extend(
        [
            LLMMessage(role="assistant", tool_calls=r1.tool_calls),
            LLMMessage(role="tool", tool_call_id="fc_a", tool_name="search_restaurants", content="{}"),
            LLMMessage(role="tool", tool_call_id="fc_b", tool_name="view_cart", content="{}"),
        ]
    )
    r2 = await provider.generate(system_instruction="sys", messages=history, tools=declarations)
    assert len(r2.tool_calls) == 1
    assert r2.tool_calls[0].thought_signature == "sig_turn_2"

    sent_turn_2 = resource.calls[1]["input"]
    assert [s["type"] for s in sent_turn_2] == [
        "user_input",
        "thought",
        "function_call",
        "function_call",
        "function_result",
        "function_result",
    ]
    assert sent_turn_2[1]["signature"] == "sig_turn_1"

    history.extend(
        [
            LLMMessage(role="assistant", tool_calls=r2.tool_calls),
            LLMMessage(role="tool", tool_call_id="fc_c", tool_name="get_menu", content="{}"),
        ]
    )
    r3 = await provider.generate(system_instruction="sys", messages=history, tools=declarations)
    assert r3.text == "Found Sweet Corner 85 menu."

    sent_turn_3 = resource.calls[2]["input"]
    thought_steps = [s for s in sent_turn_3 if s["type"] == "thought"]
    assert [s["signature"] for s in thought_steps] == ["sig_turn_1", "sig_turn_2"]


async def test_mock_provider_and_factory_configuration() -> None:
    """Factory defaults to Gemini (`gemini-3.5-flash-lite`) and supports OpenAI/Anthropic/Mock."""
    default_provider = create_llm_provider(Settings(_env_file=None))
    assert isinstance(default_provider, GeminiProvider)
    assert default_provider.model_name == "gemini-3.5-flash-lite"

    assert isinstance(
        create_llm_provider(Settings(llm_provider="openai", openai_api_key="k")),
        OpenAIProvider,
    )
    assert isinstance(
        create_llm_provider(Settings(llm_provider="anthropic", anthropic_api_key="k")),
        AnthropicProvider,
    )
    assert isinstance(
        create_llm_provider(Settings(llm_provider="mock")),
        MockLLMProvider,
    )
    with pytest.raises(LLMProviderError) as exc:
        create_llm_provider(Settings(llm_provider="unknown-vendor"))
    assert exc.value.code == "LLM_UNSUPPORTED_PROVIDER"

    mock = MockLLMProvider(
        [
            LLMResponse(
                text="Hello",
                usage=LLMUsage(input_tokens=10, output_tokens=5),
            ),
            RuntimeError("synthetic boom"),
        ]
    )
    first = await mock.generate(
        system_instruction="s",
        messages=[LLMMessage(role="user", content="hi")],
        tools=[],
    )
    assert first.text == "Hello"
    assert first.usage == LLMUsage(input_tokens=10, output_tokens=5)
    assert len(mock.calls) == 1
    with pytest.raises(LLMProviderError):
        await mock.generate(
            system_instruction="s",
            messages=[LLMMessage(role="user", content="hi")],
            tools=[],
        )
