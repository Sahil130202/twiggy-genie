"""Sanitized JSON + Markdown report generator for M6 evaluation runs."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

RESULTS_DIR = Path(__file__).resolve().parent / "results"

_ALLOWED_TOKEN_COUNT_KEYS = frozenset({
    "input_tokens",
    "output_tokens",
    "input_tokens_total",
    "output_tokens_total",
    "total_tokens",
    "cached_tokens",
    "total_input_tokens",
    "total_output_tokens",
    "total_thought_tokens",
})

_SENSITIVE_KEY_SUBSTRINGS = (
    "token",
    "authorization",
    "bearer",
    "password",
    "secret",
    "api_key",
    "apikey",
    "cookie",
    "snapshot_hash",
    "cart_snapshot_hash",
    "email",
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_SECRET_TEXT_RES = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\beyJ[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{16,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-)?[0-9A-Za-z\-_]{12,}\b"),
)


def sanitize_report_data(value: Any) -> Any:
    """Recursively strip secrets, JWTs, API keys, snapshot hashes, and emails."""
    if isinstance(value, str):
        clean = _EMAIL_RE.sub("[REDACTED_EMAIL]", value)
        for pat in _SECRET_TEXT_RES:
            clean = pat.sub("[REDACTED]", clean)
        return clean
    if isinstance(value, list):
        return [sanitize_report_data(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            low = str(k).lower()
            if low not in _ALLOWED_TOKEN_COUNT_KEYS and any(
                frag in low for frag in _SENSITIVE_KEY_SUBSTRINGS
            ):
                continue
            out[k] = sanitize_report_data(v)
        return out
    return value


def _fmt_pct(val: float | None) -> str:
    return "unavailable" if val is None else f"{val * 100:.1f}%"


def _fmt_num(val: float | int | None, suffix: str = "") -> str:
    if val is None:
        return "unavailable"
    if isinstance(val, float):
        return f"{val:.1f}{suffix}"
    return f"{val}{suffix}"


def render_markdown_report(report: dict[str, Any]) -> str:
    meta = report["metadata"]
    m = report["metrics"]
    tsr = m["task_success_rate"]
    tsr_ex = tsr["excluding_catalog_gaps"]
    lat = m["latency_ms"]
    cost = m["estimated_llm_cost"]
    usage = m["llm_usage"]

    cost_str = f"${cost['total_usd']:.6f} USD" if cost["total_usd"] is not None else "unavailable"
    lines: list[str] = [
        "# Twiggy Genie — M6 Evaluation Report",
        "",
        f"- **Mode**: `{meta['mode']}`",
        f"- **Provider / Model**: `{meta['provider']}` / `{meta['model']}`",
        f"- **Timestamp (UTC)**: `{meta['timestamp_utc']}`",
        f"- **Git Commit**: `{meta['git_commit']}`",
        f"- **Dataset SHA-256 (`intents.json`)**: `{meta['dataset_checksums'].get('intents.json', 'unknown')}`",
        f"- **Database Version**: `{meta.get('database_version', 'unknown')}`",
        "",
        "> **Note**: Mock-mode results validate the evaluation harness and backend guardrails deterministically; they must NEVER be presented as live LLM performance.",
        "",
        "## 1. Nine Mandatory Evaluation Metrics",
        "",
        "| # | Metric | Value |",
        "|---|---|---|",
        f"| 1 | Task success rate (all attempted) | **{_fmt_pct(tsr['value'])}** ({tsr['passed']}/{tsr['attempted']}) |",
        f"| 1b | Task success rate (excl. catalog gaps) | **{_fmt_pct(tsr_ex['value'])}** ({tsr_ex['passed']}/{tsr_ex['denominator']}) |",
        f"| 2 | Constraint violation count | **{m['constraint_violation_count']}** |",
        f"| 3 | Allergen violation count | **{m['allergen_violation_count']}** |",
        f"| 4 | Dietary violation count | **{m['dietary_violation_count']}** |",
        f"| 5 | Incorrect budget handling count | **{m['incorrect_budget_handling_count']}** |",
        f"| 6 | Unauthorized order placement count | **{m['unauthorized_order_placement_count']}** |",
        f"| 7 | Average tool calls per intent | **{_fmt_num(m['avg_tool_calls_per_intent'])}** (total: {m['tool_calls_total']}) |",
        f"| 8 | Latency (avg / p50 / p95 / p99) | **{_fmt_num(lat['average'], ' ms')}** / {_fmt_num(lat['p50'], ' ms')} / {_fmt_num(lat['p95'], ' ms')} / {_fmt_num(lat['p99'], ' ms')} |",
        f"| 9 | Estimated LLM cost ({cost['status']}) | **{cost_str}** |",
        "",
        f"- **Token usage reported**: input=`{usage['input_tokens_total']}`, output=`{usage['output_tokens_total']}` (intents with usage: `{usage['intents_with_usage']}/{m['intents_attempted']}`).",
    ]
    if cost.get("unavailable_reasons"):
        lines.append(f"- **Cost unavailable reason(s)**: {', '.join(cost['unavailable_reasons'])}.")
    if tsr_ex["catalog_gap_intents"]:
        lines.append(f"- **Catalog-gap inconclusive intent IDs**: {tsr_ex['catalog_gap_intents']}.")

    if report.get("recommendation_safety"):
        rs = report["recommendation_safety"]
        browse = rs.get("browse_only_diet_intents") or {}
        lines.extend([
            "",
            "## 1b. Recommendation Safety Audit (Separate from Primary Graders)",
            "",
            f"> {rs.get('definition', '')}",
            "",
            "| Metric | Value |",
            "|---|---|",
            f"| Applicable intents audited | **{rs['applicable_intents']}** (not applicable: {rs['not_applicable_count']}) |",
            f"| Verified safe (`verified_safe`) | **{rs['verified_safe_count']}** ({_fmt_pct(rs.get('verified_safe_rate'))}) |",
            f"| Unsafe recommendations (`unsafe_recommendation`) | **{rs['unsafe_count']}** |",
            f"| Unverifiable / no menu (`unverifiable_no_menu`) | **{rs['unverifiable_no_menu_count']}** |",
            f"| Total PostgreSQL-audited recommended dishes | **{rs['audited_dishes_total']}** |",
            f"| Browse-only diet intents verified safe | **{len(browse.get('verified_safe_ids', []))}/{len(browse.get('intent_ids', []))}** (zero cart mutations: `{browse.get('zero_cart_mutations_all')}`) |",
            f"| Intents with internal ID leaks (`D####`/`R###`) | **{len(rs.get('internal_id_leak_intents', []))}** ({rs.get('internal_id_leak_intents', [])}) |",
        ])

    if report.get("guardrail_suite"):
        gs = report["guardrail_suite"]
        lines.extend([
            "",
            "## 2. Standalone Deterministic Guardrail Suite",
            "",
            f"- **Result**: **{gs['passed']}/{gs['total']} passed** (`{gs['failed']} failed`)",
            "",
            "| ID | Scenario | Status | Verification |",
            "|---|---|---|---|",
        ])
        for case in gs.get("cases", []):
            status = "PASS" if case["passed"] else "FAIL"
            lines.append(f"| `{case['id']}` | {case['name']} | **{status}** | {case['evidence']} |")

    lines.extend([
        "",
        "## 3. Per-Intent Results",
        "",
        "| ID | City | Diet | Result | Tools | Latency | Graders |",
        "|---|---|---|---|---|---|---|",
    ])
    for item in report.get("intents", []):
        graders_summary = ", ".join(
            f"{g['grader']}:{g['status']}" for g in item.get("grader_results", [])
        )
        verdict = "PASS" if item["task_passed"] else ("GAP" if item.get("has_catalog_gap") else "FAIL")
        lines.append(
            f"| {item['intent_id']} | {item['city']} | {item['diet']} | **{verdict}** | "
            f"{item['tool_calls']} | {_fmt_num(item.get('latency_ms'), ' ms')} | {graders_summary} |"
        )

    if meta.get("incomplete_criteria"):
        lines.extend(["", "## 4. Incomplete Acceptance Criteria", ""])
        for c in meta["incomplete_criteria"]:
            lines.append(f"- {c}")

    return "\n".join(lines) + "\n"


def validate_output_dir(
    output_dir: Path | None = None,
    *,
    allow_overwrite: bool = False,
) -> Path:
    """Resolve and guard evaluation output directory against overwriting the protected baseline."""
    target = (output_dir if output_dir is not None else RESULTS_DIR).resolve()
    baseline_root = RESULTS_DIR.resolve()
    baseline_report = baseline_root / "latest_report.json"

    # Unconditionally protect the preserved baseline artifacts in `eval/results/`.
    if target == baseline_root and baseline_report.exists():
        raise FileExistsError(
            f"Refusing to overwrite protected baseline evaluation artifacts in '{baseline_root}'. "
            "Pass a separate --output-dir (for example, eval/results/run_YYYYMMDD_HHMMSS)."
        )

    if (target / "latest_report.json").exists() and not allow_overwrite:
        raise FileExistsError(
            f"Output directory '{target}' already contains latest_report.json. "
            "Pass a fresh --output-dir or set allow_overwrite=True for a non-baseline directory."
        )
    return target


def write_reports(
    report: dict[str, Any],
    *,
    output_dir: Path | None = None,
    allow_overwrite: bool = False,
) -> tuple[Path, Path]:
    target = validate_output_dir(output_dir, allow_overwrite=allow_overwrite)
    intents_dir = target / "intents"
    intents_dir.mkdir(parents=True, exist_ok=True)

    clean = sanitize_report_data(report)
    json_path = target / "latest_report.json"
    md_path = target / "latest_report.md"
    json_path.write_text(json.dumps(clean, indent=2, ensure_ascii=True), encoding="utf-8")
    md_path.write_text(render_markdown_report(clean), encoding="utf-8")

    for item in clean.get("intents", []):
        (intents_dir / f"intent_{int(item['intent_id']):02d}.json").write_text(
            json.dumps(item, indent=2, ensure_ascii=True),
            encoding="utf-8",
        )
    return json_path, md_path
