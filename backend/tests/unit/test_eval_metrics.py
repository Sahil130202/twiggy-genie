"""Unit tests for the nine mandatory M6 evaluation metrics and pricing rules."""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.metrics import IntentOutcome, aggregate_metrics, compute_cost, load_pricing, percentile

TEST_PRICING = {
    "currency": "USD",
    "models": {
        "gemini:gemini-helium": {
            "input_usd_per_1m": 1.5,
            "output_usd_per_1m": 7.5,
            "output_includes_thinking_tokens": True,
            "pricing_source": "https://aistudio.google.com/docs/models/gemini-helium.md#pricing",
            "effective_date": "2026-12",
            "verified": True,
        },
        "openai:gpt-4o-mini": {
            "input_usd_per_1m": None,
            "output_usd_per_1m": None,
            "verified": False,
        },
    },
}


def test_percentile_nearest_rank() -> None:
    assert percentile([], 50) is None
    vals = [100.0, 200.0, 300.0, 400.0, 500.0]
    assert percentile(vals, 50) == 300.0
    assert percentile(vals, 95) == 500.0
    assert percentile(vals, 99) == 500.0


def test_compute_cost_verified_and_unavailable_cases() -> None:
    # Verified pricing: 1,000,000 in ($1.50) + 200,000 out ($1.50) = $3.00
    ok = compute_cost("gemini", "gemini-helium", 1_000_000, 200_000, TEST_PRICING)
    assert ok["status"] == "available"
    assert ok["usd"] == 3.0
    assert ok["caveat"] is not None

    # Missing token usage -> unavailable (never $0!)
    no_tok = compute_cost("gemini", "gemini-helium", None, 100, TEST_PRICING)
    assert no_tok["status"] == "unavailable"
    assert no_tok["usd"] is None

    # Unverified pricing -> unavailable
    unver = compute_cost("openai", "gpt-4o-mini", 1000, 500, TEST_PRICING)
    assert unver["status"] == "unavailable"
    assert unver["usd"] is None

    # Unknown model -> unavailable
    unknown = compute_cost("mock", "mock-v1", 1000, 500, TEST_PRICING)
    assert unknown["status"] == "unavailable"
    assert unknown["usd"] is None


def test_aggregate_metrics_all_nine_mandatory_metrics() -> None:
    outcomes = [
        IntentOutcome(
            intent_id=1,
            completed=True,
            task_passed=True,
            grader_results=[{"status": "pass"}],
            violations={"allergen": [], "diet": [], "spending_cap": [], "budget_handling": [], "availability": [], "unauthorized_order": []},
            tool_calls=4,
            sse_tool_calls=4,
            latency_ms=100.0,
            input_tokens=100_000,
            output_tokens=10_000,
            provider="gemini",
            model="gemini-helium",
        ),
        IntentOutcome(
            intent_id=2,
            completed=True,
            task_passed=False,
            grader_results=[{"status": "inconclusive_catalog_gap"}],
            violations={"allergen": ["a1"], "diet": ["d1"], "spending_cap": ["c1"], "budget_handling": ["c1", "b2"], "availability": [], "unauthorized_order": ["u1"]},
            tool_calls=2,
            sse_tool_calls=3,  # mismatch detected
            latency_ms=500.0,
            input_tokens=200_000,
            output_tokens=20_000,
            provider="gemini",
            model="gemini-helium",
        ),
    ]
    m = aggregate_metrics(outcomes, TEST_PRICING)
    assert m["intents_attempted"] == 2
    assert m["intents_completed"] == 2
    assert m["task_success_rate"]["value"] == 0.5
    assert m["task_success_rate"]["excluding_catalog_gaps"]["value"] == 1.0
    assert m["allergen_violation_count"] == 1
    assert m["dietary_violation_count"] == 1
    assert m["spending_cap_violation_count"] == 1
    assert m["incorrect_budget_handling_count"] == 2
    assert m["unauthorized_order_placement_count"] == 1
    assert m["constraint_violation_count"] == 4
    assert m["avg_tool_calls_per_intent"] == 3.0
    assert m["tool_call_crosscheck_mismatches"] == [2]
    assert m["latency_ms"]["average"] == 300.0
    assert m["latency_ms"]["p50"] == 100.0
    assert m["latency_ms"]["p95"] == 500.0
    assert m["latency_ms"]["p99"] == 500.0
    assert m["llm_usage"]["input_tokens_total"] == 300_000
    assert m["llm_usage"]["output_tokens_total"] == 30_000
    # 0.3M * 1.5 + 0.03M * 7.5 = 0.45 + 0.225 = 0.675 USD
    assert m["estimated_llm_cost"]["status"] == "complete"
    assert m["estimated_llm_cost"]["total_usd"] == 0.675


def test_aggregate_metrics_reports_unavailable_cost_for_mock_runs() -> None:
    outcomes = [
        IntentOutcome(
            intent_id=1,
            completed=True,
            task_passed=True,
            tool_calls=2,
            sse_tool_calls=2,
            latency_ms=50.0,
            input_tokens=None,
            output_tokens=None,
            provider="mock",
            model="mock-eval-harness-v1",
        )
    ]
    m = aggregate_metrics(outcomes, TEST_PRICING)
    assert m["estimated_llm_cost"]["status"] == "unavailable"
    assert m["estimated_llm_cost"]["total_usd"] is None
    assert m["llm_usage"]["input_tokens_total"] is None


def test_compute_cost_gemini_3_5_flash_lite_from_model_pricing_json() -> None:
    """Verify gemini:gemini-3.5-flash-lite pricing entry and exact cost calculation."""
    pricing = load_pricing()
    entry = pricing["models"]["gemini:gemini-3.5-flash-lite"]
    assert entry["provider"] == "gemini"
    assert entry["model"] == "gemini-3.5-flash-lite"
    assert entry["input_usd_per_1m"] == 0.3
    assert entry["output_usd_per_1m"] == 2.5
    assert entry["cached_input_usd_per_1m"] == 0.03
    assert entry["pricing_source"] == "https://ai.google.dev/gemini-api/docs/pricing"
    assert entry["verified"] is True

    # 1,000,000 input ($0.30) + 1,000,000 output ($2.50) = $2.80
    exact_1m = compute_cost("gemini", "gemini-3.5-flash-lite", 1_000_000, 1_000_000, pricing)
    assert exact_1m["status"] == "available"
    assert exact_1m["usd"] == 2.8

    # Smoke-test token counts: 30,532 input ($0.0091596) + 513 output ($0.0012825) = $0.0104421
    smoke = compute_cost("gemini", "gemini-3.5-flash-lite", 30_532, 513, pricing)
    assert smoke["status"] == "available"
    assert smoke["usd"] == 0.0104421
    assert smoke["pricing_source"] == "https://ai.google.dev/gemini-api/docs/pricing"
