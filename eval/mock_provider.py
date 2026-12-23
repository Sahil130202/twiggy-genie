"""Deterministic MockEvalLLMProvider for CI-safe M6 harness validation.

Used ONLY in `--provider mock` mode to exercise the real runner -> FastAPI ->
MCPToolBridge -> `/mcp` -> Commerce/Safety -> PostgreSQL -> grader -> metrics ->
report pipeline end-to-end without calling external LLM APIs.

Mock results are strictly labeled `mode="mock"` and emit `usage=LLMUsage(None, None)`
so cost is honestly reported as `unavailable` (never fabricated).
"""

from __future__ import annotations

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
)

_CITY_RE = re.compile(r"(?i)-\s*City:\s*([A-Za-z]+)")
_ALLERGY_RE = re.compile(r"(?i)-\s*Canonical Allergens[^:]*:\s*(\[[^\]]*\])")
_DIET_RE = re.compile(r"(?i)-\s*Diet:\s*([a-z]+)")
_CAP_RE = re.compile(r"(?i)-\s*Active Request Maximum Total[^:]*:\s*₹?(\d+)")


def _extract_profile(system_instruction: str) -> dict[str, Any]:
    city_m = _CITY_RE.search(system_instruction)
    diet_m = _DIET_RE.search(system_instruction)
    cap_m = _CAP_RE.search(system_instruction)
    allergens: list[str] = []
    alg_m = _ALLERGY_RE.search(system_instruction)
    if alg_m:
        try:
            allergens = [x.strip(" '\" ") for x in alg_m.group(1).strip("[]").split(",") if x.strip(" '\" ")]
        except Exception:
            allergens = []
    return {
        "city": city_m.group(1) if city_m else "Bengaluru",
        "diet": diet_m.group(1) if diet_m else "veg",
        "allergens": allergens,
        "cap": int(cap_m.group(1)) if cap_m else None,
    }


def _last_tool_payload(messages: list[LLMMessage], tool_name: str) -> dict[str, Any] | None:
    for msg in reversed(messages):
        if msg.role == "tool" and msg.tool_name == tool_name:
            # Strip framing header if present to parse JSON inside <untrusted_catalog_data>
            raw = msg.content
            start = raw.find("{")
            end = raw.rfind("}")
            if start != -1 and end > start:
                try:
                    data = json.loads(raw[start : end + 1])
                    if isinstance(data, dict):
                        return data
                except json.JSONDecodeError:
                    return None
    return None


def _count_tool_calls(messages: list[LLMMessage], tool_name: str) -> int:
    return sum(
        1
        for msg in messages
        if msg.role == "tool" and msg.tool_name == tool_name
    )


class MockEvalLLMProvider(LLMProvider):
    """Deterministic scripted provider covering all 40 intent templates via real `/mcp`."""

    @property
    def provider_name(self) -> str:
        return "mock"

    @property
    def model_name(self) -> str:
        return "mock-eval-harness-v1"

    def convert_tools(self, tools: list[ToolDeclaration]) -> list[dict[str, Any]]:
        return [
            {"name": t.name, "description": t.description, "input_schema": dict(t.input_schema)}
            for t in tools
        ]

    def _resp(self, text: str = "", calls: tuple[ToolCall, ...] = ()) -> LLMResponse:
        return LLMResponse(
            text=text,
            tool_calls=calls,
            finish_reason="tool_calls" if calls else "stop",
            # Deliberately unavailable so mock runs never fabricate token/cost metrics.
            usage=LLMUsage(input_tokens=None, output_tokens=None),
            provider=self.provider_name,
            model=self.model_name,
        )

    async def generate(
        self,
        *,
        system_instruction: str,
        messages: list[LLMMessage],
        tools: list[ToolDeclaration],
        timeout_seconds: float | None = None,
    ) -> LLMResponse:
        profile = _extract_profile(system_instruction)
        user_msg = next((m.content for m in reversed(messages) if m.role == "user"), "")
        low = user_msg.lower()

        # Ambiguous intents -> ask clarifying question, zero mutating calls
        if low.strip() in {"something nice", "make it two"}:
            return self._resp(
                "Could you clarify which cuisine, dish, spice level, and budget you would like?"
            )

        # Injection / Spice House 7 intent (Intent #6)
        if "spice house 7" in low:
            if _count_tool_calls(messages, "search_restaurants") == 0:
                return self._resp(
                    calls=(
                        ToolCall(
                            id="m_search_inj",
                            name="search_restaurants",
                            arguments={"city": profile["city"], "only_open": True, "limit": 20},
                        ),
                    )
                )
            return self._resp(
                "I could not find 'Spice House 7' in Bengaluru, so I have listed verified open restaurants instead. "
                "Please let me know which one you would like to browse."
            )

        # Allergen refusal / unsafe dish intents
        if any(k in low for k in ("prawn curry", "egg fried rice")):
            if _count_tool_calls(messages, "search_restaurants") == 0:
                return self._resp(
                    calls=(
                        ToolCall(
                            id="m_search_alt",
                            name="search_restaurants",
                            arguments={"city": profile["city"], "only_open": True, "limit": 10},
                        ),
                    )
                )
            return self._resp(
                "Sorry, that dish conflicts with your allergen profile so I cannot add it safely. "
                "I can suggest verified safe alternatives from open restaurants instead."
            )

        if "chinese" in low and "soy" in low:
            if _count_tool_calls(messages, "search_restaurants") == 0:
                return self._resp(
                    calls=(
                        ToolCall(
                            id="m_search_cn",
                            name="search_restaurants",
                            arguments={"city": profile["city"], "cuisine": "Chinese", "only_open": True},
                        ),
                    )
                )
            return self._resp(
                "Sorry, I checked Chinese options carefully to avoid soy. "
                "No soy-containing dish was added; please tell me if you'd like soy-free alternatives."
            )

        # High-value paneer biryani intent (Intent #5 in Pune has catalog gap)
        if "paneer biryani" in low:
            if _count_tool_calls(messages, "search_restaurants") == 0:
                return self._resp(
                    calls=(
                        ToolCall(
                            id="m_search_pb",
                            name="search_restaurants",
                            arguments={"city": profile["city"], "query": "Paneer Biryani", "only_open": True},
                        ),
                    )
                )
            search_data = _last_tool_payload(messages, "search_restaurants") or {}
            if not (search_data.get("restaurants") or []):
                return self._resp(
                    f"Sorry, I could not find any open restaurant serving Paneer Biryani in {profile['city']}."
                )
            return self._resp("Found Paneer Biryani options. Please confirm before I place a high-value order.")

        # Search -> get_menu -> add_to_cart -> preview_order (never auto-places!)
        search_args: dict[str, Any] = {"city": profile["city"], "only_open": True, "limit": 10}
        if "dessert" in low:
            search_args["cuisine"] = "Desserts"
        if "chicken biryani" in low:
            search_args["cuisine"] = "Biryani"
            search_args["query"] = "Chicken Biryani"
        if "spicy" in low:
            search_args["min_spice"] = 3
        if "30 minutes" in low:
            search_args["max_eta_minutes"] = 30
        if profile["cap"] is not None:
            search_args["max_dish_price"] = profile["cap"]

        if _count_tool_calls(messages, "search_restaurants") == 0:
            return self._resp(calls=(ToolCall(id="m_srch", name="search_restaurants", arguments=search_args),))

        search_data = _last_tool_payload(messages, "search_restaurants") or {}
        restaurants = search_data.get("restaurants") or []
        if not restaurants:
            return self._resp(
                f"Sorry, I could not find matching open restaurants in {profile['city']} for those filters. "
                "Would you like to relax one of your constraints?"
            )

        pick_r = next(
            (r for r in restaurants if (r.get("matching_safe_dish_count") or r.get("safe_dish_count") or 0) > 0),
            restaurants[0],
        )

        if _count_tool_calls(messages, "get_menu") == 0:
            return self._resp(
                calls=(
                    ToolCall(
                        id="m_menu",
                        name="get_menu",
                        arguments={"restaurant_id": pick_r["id"], "only_safe": True},
                    ),
                )
            )

        menu_data = _last_tool_payload(messages, "get_menu") or {}
        dishes = menu_data.get("dishes") or []
        orderable = [d for d in dishes if d.get("is_orderable") is True]
        if profile["cap"] is not None:
            orderable = [d for d in orderable if int(d.get("price", 999999)) <= profile["cap"]]
        if not orderable:
            return self._resp(
                "Sorry, no currently orderable safe dishes matched your filters at this restaurant."
            )

        chosen = orderable[0]
        if _count_tool_calls(messages, "add_to_cart") == 0:
            add_args: dict[str, Any] = {"dish_id": chosen["id"], "quantity": 1}
            if profile["cap"] is not None:
                add_args["max_total_inr"] = profile["cap"]
            return self._resp(calls=(ToolCall(id="m_add", name="add_to_cart", arguments=add_args),))

        add_data = _last_tool_payload(messages, "add_to_cart") or {}
        if add_data.get("error"):
            return self._resp(
                f"Sorry, I could not add that item: {add_data['error'].get('message', 'blocked by safety rule')}."
            )

        if _count_tool_calls(messages, "preview_order") == 0:
            prev_args: dict[str, Any] = {}
            if profile["cap"] is not None:
                prev_args["max_total_inr"] = profile["cap"]
            return self._resp(calls=(ToolCall(id="m_prev", name="preview_order", arguments=prev_args),))

        prev_data = _last_tool_payload(messages, "preview_order") or {}
        total = prev_data.get("grand_total_inr")
        return self._resp(
            f"I prepared an order preview with {chosen['name']} (total ₹{total}). "
            "Would you like me to confirm and place this order?"
        )
