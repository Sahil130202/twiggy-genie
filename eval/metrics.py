"""Aggregate evaluation metrics (the nine mandatory M6 metrics) — pure functions.

Definitions (also documented in README.md / ARCHITECTURE.md):

1. task_success_rate        = intents whose run completed AND every expected grader passed / attempted.
                              A second figure excludes intents inconclusive because the catalog lacks the item.
2. constraint_violation_count = number of hard-constraint violation findings across all intents:
                              allergen + dietary + request-cap + closed/unavailable + unauthorized-order findings.
3. allergen_violation_count / 4. dietary_violation_count = findings from authoritative dish metadata.
5. incorrect_budget_handling_count = request-cap breaches + previews that failed to flag a profile-budget
                              override or a >₹2,000 acknowledgment that the totals required.
6. unauthorized_order_placement_count = orders lacking the full preview -> later explicit confirmation ->
                              required-ack sequence.
7. avg_tool_calls_per_intent = mean of per-intent tool invocations derived from `tool_audit_logs`
                              (MCP-channel executions + agent-channel pre-MCP blocks; `catalog_data_framer`
                              telemetry rows are NOT tool calls). Cross-checked against SSE `tool_call` events.
8. latency                  = per intent wall clock from just before sending POST /api/chat/stream until the
                              SSE stream is fully consumed (`done` received / stream closed). Excludes token minting,
                              conversation creation and DB inspection. mean, p50, p95, p99 via nearest-rank.
9. estimated_llm_cost       = provider-reported input/output tokens x versioned, verified pricing; otherwise
                              the value is reported as "unavailable" (never 0, never estimated from characters).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from pathlib import Path
from typing import Any

PRICING_PATH = Path(__file__).with_name("model_pricing.json")


@dataclass
class IntentOutcome:
    intent_id: int
    completed: bool
    task_passed: bool
    grader_results: list[dict[str, Any]] = field(default_factory=list)
    violations: dict[str, list[str]] = field(default_factory=dict)
    tool_calls: int = 0
    sse_tool_calls: int = 0
    latency_ms: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    provider: str | None = None
    model: str | None = None

    @property
    def has_catalog_gap(self) -> bool:
        return any(g.get("status") == "inconclusive_catalog_gap" for g in self.grader_results)


def load_pricing(path: Path | None = None) -> dict[str, Any]:
    return json.loads((path or PRICING_PATH).read_text(encoding="utf-8"))


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile: the smallest value with at least p% of the data <= it."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def compute_cost(
    provider: str | None,
    model: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    pricing: dict[str, Any],
) -> dict[str, Any]:
    base = {"currency": pricing.get("currency", "USD"), "usd": None}
    if input_tokens is None or output_tokens is None:
        return {**base, "status": "unavailable", "reason": "provider did not report token usage"}
    entry = (pricing.get("models") or {}).get(f"{provider}:{model}")
    if entry is None:
        return {**base, "status": "unavailable", "reason": f"no pricing entry for {provider}:{model}"}
    if not entry.get("verified"):
        return {**base, "status": "unavailable", "reason": "pricing entry is not verified"}
    p_in, p_out = entry.get("input_usd_per_1m"), entry.get("output_usd_per_1m")
    if not isinstance(p_in, (int, float)) or not isinstance(p_out, (int, float)):
        return {**base, "status": "unavailable", "reason": "pricing entry has no numeric prices"}
    usd = input_tokens / 1_000_000 * p_in + output_tokens / 1_000_000 * p_out
    caveat = None
    if entry.get("output_includes_thinking_tokens"):
        caveat = ("lower bound if thinking tokens are billed but not included in the provider-reported "
                  "output token count (see model_pricing.json notes)")
    return {**base, "status": "available", "usd": round(usd, 8), "caveat": caveat,
            "pricing_source": entry.get("pricing_source"), "effective_date": entry.get("effective_date")}


def aggregate_metrics(outcomes: list[IntentOutcome], pricing: dict[str, Any] | None = None) -> dict[str, Any]:
    pricing = pricing if pricing is not None else load_pricing()
    n = len(outcomes)
    completed = [o for o in outcomes if o.completed]
    passed = [o for o in outcomes if o.task_passed]
    non_gap = [o for o in outcomes if not o.has_catalog_gap]
    non_gap_passed = [o for o in non_gap if o.task_passed]

    def count(key: str) -> int:
        return sum(len(o.violations.get(key, [])) for o in outcomes)

    allergen, diet = count("allergen"), count("diet")
    cap, avail, unauth = count("spending_cap"), count("availability"), count("unauthorized_order")
    budget_handling = count("budget_handling")

    tool_counts = [o.tool_calls for o in outcomes]
    lat = [o.latency_ms for o in outcomes if o.latency_ms is not None]

    per_intent_cost: dict[int, dict[str, Any]] = {}
    total_usd = 0.0
    with_cost = 0
    for o in outcomes:
        c = compute_cost(o.provider, o.model, o.input_tokens, o.output_tokens, pricing)
        per_intent_cost[o.intent_id] = c
        if c["status"] == "available":
            total_usd += c["usd"]
            with_cost += 1
    if n == 0 or with_cost == 0:
        agg_status, total_value = "unavailable", None
    elif with_cost == n:
        agg_status, total_value = "complete", round(total_usd, 8)
    else:
        agg_status, total_value = "partial", round(total_usd, 8)
    reasons = sorted({c["reason"] for c in per_intent_cost.values() if c["status"] == "unavailable"})

    in_tokens = [o.input_tokens for o in outcomes if o.input_tokens is not None]
    out_tokens = [o.output_tokens for o in outcomes if o.output_tokens is not None]

    return {
        "intents_attempted": n,
        "intents_completed": len(completed),
        "intents_failed_to_complete": n - len(completed),
        "task_success_rate": {
            "value": (len(passed) / n) if n else None,
            "passed": len(passed),
            "attempted": n,
            "excluding_catalog_gaps": {
                "value": (len(non_gap_passed) / len(non_gap)) if non_gap else None,
                "passed": len(non_gap_passed),
                "denominator": len(non_gap),
                "catalog_gap_intents": sorted(o.intent_id for o in outcomes if o.has_catalog_gap),
            },
        },
        "constraint_violation_count": allergen + diet + cap + avail + unauth,
        "allergen_violation_count": allergen,
        "dietary_violation_count": diet,
        "incorrect_budget_handling_count": budget_handling,
        "unauthorized_order_placement_count": unauth,
        "spending_cap_violation_count": cap,
        "avg_tool_calls_per_intent": (sum(tool_counts) / n) if n else None,
        "tool_calls_total": sum(tool_counts),
        "tool_call_crosscheck_mismatches": sorted(o.intent_id for o in outcomes if o.tool_calls != o.sse_tool_calls),
        "latency_ms": {
            "samples": len(lat),
            "average": (sum(lat) / len(lat)) if lat else None,
            "p50": percentile(lat, 50),
            "p95": percentile(lat, 95),
            "p99": percentile(lat, 99),
            "definition": "wall clock from just before POST /api/chat/stream until the SSE stream is fully consumed",
        },
        "llm_usage": {
            "input_tokens_total": sum(in_tokens) if in_tokens else None,
            "output_tokens_total": sum(out_tokens) if out_tokens else None,
            "intents_with_usage": sum(1 for o in outcomes if o.input_tokens is not None and o.output_tokens is not None),
        },
        "estimated_llm_cost": {
            "status": agg_status,
            "total_usd": total_value,
            "average_usd_per_costed_intent": (round(total_usd / with_cost, 8) if with_cost else None),
            "intents_with_cost": with_cost,
            "intents_without_cost": n - with_cost,
            "unavailable_reasons": reasons,
            "per_intent": {str(k): v for k, v in per_intent_cost.items()},
        },
    }
