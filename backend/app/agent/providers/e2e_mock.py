"""Deterministic E2E MockLLMProvider for browser E2E testing against live FastAPI + MCP + PostgreSQL (O-1).

NEVER enabled in production (`main.py` rejects `LLM_PROVIDER=mock` when `is_production=True`).
All commerce, safety, confirmation, and persistence operations still execute through the real
authenticated `/mcp` Streamable HTTP server and authoritative M5 backend guardrails.
"""

from collections.abc import Sequence
import json
import re
from typing import Any

from app.agent.providers.base import (
    LLMMessage,
    LLMProvider,
    LLMResponse,
    LLMUsage,
    ToolCall,
    ToolDeclaration,
    clone_tool_schema,
)

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def _latest_user_text(messages: Sequence[LLMMessage]) -> str:
    for msg in reversed(messages):
        if msg.role == "user" and msg.content:
            return msg.content
    return ""


def _tool_results_since_last_user(messages: Sequence[LLMMessage]) -> list[LLMMessage]:
    results: list[LLMMessage] = []
    for msg in reversed(messages):
        if msg.role == "user":
            break
        if msg.role == "tool":
            results.append(msg)
    results.reverse()
    return results


def _unwrap_tool_data(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    inner = parsed.get("data")
    return inner if isinstance(inner, dict) else parsed


def _find_latest_preview_confirmation(messages: Sequence[LLMMessage]) -> dict[str, Any] | None:
    for msg in reversed(messages):
        if msg.role == "tool" and msg.tool_name == "preview_order" and msg.content:
            data = _unwrap_tool_data(msg.content)
            if data.get("confirmation_id"):
                return data
    return None


class DeterministicE2EMockProvider(LLMProvider):
    """Keyword-routed deterministic tool-calling provider for Playwright Chromium E2E runs."""

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def model_name(self) -> str:
        return "mock-e2e-genie-v1"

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
        _ = (system_instruction, timeout_seconds)
        user_text = _latest_user_text(messages)
        lower = user_text.lower()
        turn_tools = _tool_results_since_last_user(messages)
        usage = LLMUsage(input_tokens=42, output_tokens=24)

        # Tool-free synthesis or after tool calls already ran for this user turn.
        if not tools or turn_tools:
            if turn_tools:
                last_tool = turn_tools[-1]
                tool_name = last_tool.tool_name or ""
                try:
                    raw_parsed = json.loads(last_tool.content or "{}")
                except json.JSONDecodeError:
                    raw_parsed = {}
                data = _unwrap_tool_data(last_tool.content)
                err_obj = (
                    raw_parsed.get("error")
                    if isinstance(raw_parsed, dict) and raw_parsed.get("error")
                    else data.get("error")
                )

                if tool_name == "search_restaurants":
                    restaurants = data.get("restaurants") or []
                    names = ", ".join(
                        str(r.get("name", "")) for r in restaurants[:3] if isinstance(r, dict)
                    )
                    return LLMResponse(
                        text=(
                            f"Here are matching restaurants in Bengaluru: {names}. "
                            "You can click View menu on any card to inspect dishes and add items directly."
                        ),
                        tool_calls=(),
                        finish_reason="stop",
                        usage=usage,
                        provider=self.provider_name,
                        model=self.model_name,
                    )

                if tool_name == "add_to_cart":
                    if err_obj:
                        code = (
                            err_obj.get("code", "BLOCKED")
                            if isinstance(err_obj, dict)
                            else str(err_obj)
                        )
                        msg = (
                            err_obj.get("message", "Blocked by safety profile.")
                            if isinstance(err_obj, dict)
                            else "Blocked by safety profile."
                        )
                        return LLMResponse(
                            text=(
                                f"I blocked that item ({code}): {msg} "
                                "Please use the consent card above if you want to save this allergy permanently."
                            ),
                            tool_calls=(),
                            finish_reason="stop",
                            usage=usage,
                            provider=self.provider_name,
                            model=self.model_name,
                        )
                    return LLMResponse(
                        text="Added the item to your cart. Let me know when you want to preview your order.",
                        tool_calls=(),
                        finish_reason="stop",
                        usage=usage,
                        provider=self.provider_name,
                        model=self.model_name,
                    )

                if tool_name == "preview_order":
                    if err_obj:
                        msg = (
                            err_obj.get("message", "Could not preview your order.")
                            if isinstance(err_obj, dict)
                            else str(err_obj)
                        )
                        return LLMResponse(
                            text=f"I could not create an order preview: {msg}",
                            tool_calls=(),
                            finish_reason="stop",
                            usage=usage,
                            provider=self.provider_name,
                            model=self.model_name,
                        )
                    total = data.get("grand_total_inr", 0)
                    rname = data.get("restaurant_name", "the restaurant")
                    return LLMResponse(
                        text=(
                            f"Your order preview from {rname} totals ₹{total}. "
                            "Review the card below and confirm explicitly when ready."
                        ),
                        tool_calls=(),
                        finish_reason="stop",
                        usage=usage,
                        provider=self.provider_name,
                        model=self.model_name,
                    )

                if tool_name == "place_order":
                    if err_obj:
                        msg = (
                            err_obj.get("message", "Order placement was blocked.")
                            if isinstance(err_obj, dict)
                            else str(err_obj)
                        )
                        return LLMResponse(
                            text=f"Order could not be placed: {msg}",
                            tool_calls=(),
                            finish_reason="stop",
                            usage=usage,
                            provider=self.provider_name,
                            model=self.model_name,
                        )
                    oid = str(data.get("id", ""))[:8]
                    return LLMResponse(
                        text=f"Your order #{oid} has been placed successfully! You can track or cancel it from the Orders panel.",
                        tool_calls=(),
                        finish_reason="stop",
                        usage=usage,
                        provider=self.provider_name,
                        model=self.model_name,
                    )

            return LLMResponse(
                text="Done! Let me know what you would like to do next.",
                tool_calls=(),
                finish_reason="stop",
                usage=usage,
                provider=self.provider_name,
                model=self.model_name,
            )

        # First step of a user turn — dispatch deterministic MCP tool calls.
        if "fish" in lower and ("allerg" in lower or "fish fry" in lower):
            return LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        id="e2e_tc_fish",
                        name="add_to_cart",
                        arguments={"dish_id": "D0352", "quantity": 1},
                    ),
                ),
                finish_reason="tool_calls",
                usage=usage,
                provider=self.provider_name,
                model=self.model_name,
            )

        if "sesame" in lower and "allerg" in lower:
            return LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        id="e2e_tc_sesame",
                        name="add_to_cart",
                        arguments={"dish_id": "D0001", "quantity": 1},
                    ),
                ),
                finish_reason="tool_calls",
                usage=usage,
                provider=self.provider_name,
                model=self.model_name,
            )

        if "south indian" in lower or "restaurants" in lower or "recommend" in lower:
            return LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        id="e2e_tc_search",
                        name="search_restaurants",
                        arguments={"city": "Bengaluru", "cuisine": "South Indian"},
                    ),
                ),
                finish_reason="tool_calls",
                usage=usage,
                provider=self.provider_name,
                model=self.model_name,
            )

        if "preview" in lower:
            return LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        id="e2e_tc_preview",
                        name="preview_order",
                        arguments={},
                    ),
                ),
                finish_reason="tool_calls",
                usage=usage,
                provider=self.provider_name,
                model=self.model_name,
            )

        if (
            "place this order" in lower
            or "place the order" in lower
            or "confirm" in lower
            or "yes, please place" in lower
        ):
            prev = _find_latest_preview_confirmation(messages)
            conf_id = str(prev["confirmation_id"]) if prev else ""
            if not conf_id:
                sys_match = re.search(
                    r"confirmation[_\s-]*id[^0-9a-f]*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
                    system_instruction,
                    re.IGNORECASE,
                )
                if sys_match:
                    conf_id = sys_match.group(1)
            if not conf_id:
                match = _UUID_RE.search(user_text) or _UUID_RE.search(system_instruction)
                conf_id = match.group(0) if match else ""
            if conf_id:
                args: dict[str, Any] = {"confirmation_id": conf_id}
                if prev and prev.get("requires_high_value_ack"):
                    args["confirm_high_value"] = True
                if prev and prev.get("requires_budget_override_ack"):
                    args["confirm_budget_override"] = True
                return LLMResponse(
                    text="",
                    tool_calls=(
                        ToolCall(
                            id="e2e_tc_place",
                            name="place_order",
                            arguments=args,
                        ),
                    ),
                    finish_reason="tool_calls",
                    usage=usage,
                    provider=self.provider_name,
                    model=self.model_name,
                )

        if "add dish" in lower:
            return LLMResponse(
                text="",
                tool_calls=(
                    ToolCall(
                        id="e2e_tc_add",
                        name="add_to_cart",
                        arguments={"dish_id": "D0001", "quantity": 1},
                    ),
                ),
                finish_reason="tool_calls",
                usage=usage,
                provider=self.provider_name,
                model=self.model_name,
            )

        return LLMResponse(
            text="Hi! Ask me to search restaurants, preview your order, or check dietary safety.",
            tool_calls=(),
            finish_reason="stop",
            usage=usage,
            provider=self.provider_name,
            model=self.model_name,
        )
