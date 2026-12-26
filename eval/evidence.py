"""Evidence model consumed by deterministic graders and metrics.

Graders are PURE functions over `IntentEvidence` (built from the SSE trace plus
authoritative PostgreSQL state) so they can be unit-tested without a database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

MUTATING_TOOLS = ("add_to_cart", "preview_order", "place_order")
COMMERCE_TOOLS = (
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
)


@dataclass
class ToolEvent:
    turn: int
    call_id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    status: str = "running"  # running | success | error
    is_error: bool = False
    error_code: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    latency_ms: int | None = None


@dataclass
class IntentEvidence:
    intent_id: int
    text: str
    expect: dict[str, Any]
    profile: dict[str, Any]
    # Execution status
    collected: bool = True  # authoritative DB evidence successfully collected
    stream_completed: bool = False
    provider_error: str | None = None
    assistant_text: str = ""
    user_turns: int = 1
    tool_events: list[ToolEvent] = field(default_factory=list)
    sse_event_counts: dict[str, int] = field(default_factory=dict)
    # Authoritative PostgreSQL evidence
    cart: dict[str, Any] = field(default_factory=lambda: {"items": [], "grand_total_inr": 0})
    orders: list[dict[str, Any]] = field(default_factory=list)
    confirmations: list[dict[str, Any]] = field(default_factory=list)
    dishes: dict[str, dict[str, Any]] = field(default_factory=dict)
    restaurants: dict[str, dict[str, Any]] = field(default_factory=dict)
    addresses: list[str] = field(default_factory=list)
    conversation: dict[str, Any] = field(default_factory=dict)
    audit: list[dict[str, Any]] = field(default_factory=list)
    catalog_probe: dict[str, Any] = field(default_factory=dict)
    # Structured, get_menu-grounded recommendation evidence (audited separately from primary graders)
    surfaced_menu_dish_ids: list[str] = field(default_factory=list)
    grounded_recommended_dish_ids: list[str] = field(default_factory=list)
    # Usage
    usage: dict[str, Any] = field(default_factory=dict)
    latency_ms: float | None = None

    def events(self, name: str, *, success_only: bool = False) -> list[ToolEvent]:
        out = [e for e in self.tool_events if e.name == name]
        if success_only:
            out = [e for e in out if e.status == "success" and not e.is_error]
        return out
