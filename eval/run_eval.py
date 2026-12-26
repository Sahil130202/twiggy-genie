"""End-to-end M6 evaluation runner executing the original 40 intents via real `/api/chat/stream`.

Every intent runs with:
- A fresh isolated user created via `POST /api/eval/token`
- A fresh conversation created via `POST /api/conversations`
- Real SSE streaming through `POST /api/chat/stream` -> MCPToolBridge -> `/mcp` -> Commerce -> PostgreSQL
- Authoritative DB evidence collection + all 8 deterministic graders + 9 mandatory metrics

Usage:
    cd backend
    uv run python -m eval.run_eval --provider mock
    uv run python -m eval.run_eval --provider gemini --concurrency 2 --retry 2
    uv run python -m eval.run_eval --provider mock --ids 1,2,3,5,6
    uv run python -m eval.run_eval --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

from eval.app_harness import (
    DATASET_DIR,
    alembic_upgrade_head,
    asgi_client,
    build_settings,
    resolve_database_url,
    running_app,
    seed_if_needed,
)
from eval.collector import collect_db_evidence, orders_exist_for
from eval.evidence import IntentEvidence, ToolEvent
from eval.graders import detect_violations, grade_intent
from eval.metrics import IntentOutcome, aggregate_metrics, load_pricing
from eval.mock_provider import MockEvalLLMProvider
from eval.recommendation_audit import (
    aggregate_recommendation_safety,
    audit_recommendations,
)
from eval.report import validate_output_dir, write_reports
from eval.sse import SSEParser


def _dataset_checksums() -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(DATASET_DIR.iterdir()):
        if p.is_file():
            out[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _git_commit() -> str:
    res = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout.strip() if res.returncode == 0 else "unknown"


def _load_intents(
    *,
    ids_filter: set[int] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    raw = json.loads((DATASET_DIR / "intents.json").read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else raw.get("intents", [])
    if ids_filter:
        items = [i for i in items if int(i["id"]) in ids_filter]
    if limit is not None and limit >= 0:
        items = items[:limit]
    return items


def _resolve_provider(provider_name: str, settings: Any) -> Any:
    if provider_name == "mock":
        return MockEvalLLMProvider()
    from app.agent.providers.factory import create_llm_provider

    # Ensure factory uses requested provider
    settings = settings.model_copy(update={"llm_provider": provider_name})
    return create_llm_provider(settings)


def _is_transient_provider_error(err_text: str | None) -> bool:
    if not err_text:
        return False
    low = err_text.lower()
    return any(tok in low for tok in ("429", "rate limit", "timeout", "temporarily unavailable", "503"))


async def _run_single_intent(
    *,
    intent: dict[str, Any],
    app: Any,
    client: Any,
    session_factory: Any,
    max_retries: int,
) -> dict[str, Any]:
    from sqlalchemy import text

    intent_id = int(intent["id"])
    profile_in = intent["profile"]
    eval_payload: dict[str, Any] = {
        "diet": profile_in["diet"],
        "allergens": profile_in.get("allergens", []),
        "city": profile_in["city"],
    }
    if profile_in.get("budget") is not None:
        eval_payload["budget"] = int(profile_in["budget"])

    # 1. Fresh isolated user via POST /api/eval/token
    tok_resp = await client.post("/api/eval/token", json=eval_payload)
    if tok_resp.status_code != 200:
        raise RuntimeError(f"POST /api/eval/token failed ({tok_resp.status_code}) for intent {intent_id}")
    token = tok_resp.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Resolve user_id strictly server-side from /api/auth/me
    me_resp = await client.get("/api/auth/me", headers=headers)
    me_resp.raise_for_status()
    user_id = uuid.UUID(me_resp.json()["id"])

    # 2. Fresh conversation via POST /api/conversations
    conv_resp = await client.post("/api/conversations", headers=headers)
    conv_resp.raise_for_status()
    conv_id = uuid.UUID(conv_resp.json()["id"])

    ev = IntentEvidence(
        intent_id=intent_id,
        text=intent["text"],
        expect=dict(intent.get("expect") or {}),
        profile=dict(profile_in),
        user_turns=1,
    )

    attempts = 0
    retries_used = 0
    started = time.perf_counter()

    while True:
        attempts += 1
        ev.tool_events = []
        ev.assistant_text = ""
        ev.sse_event_counts = {}
        ev.stream_completed = False
        ev.provider_error = None
        tool_by_id: dict[str, ToolEvent] = {}
        parser = SSEParser()

        try:
            async with client.stream(
                "POST",
                "/api/chat/stream",
                headers=headers,
                json={"conversation_id": str(conv_id), "message": intent["text"]},
            ) as resp:
                if resp.status_code != 200:
                    ev.provider_error = f"HTTP_{resp.status_code}"
                else:
                    async for chunk in resp.aiter_text():
                        for sse_ev in parser.feed(chunk):
                            _apply_sse_event(ev, tool_by_id, sse_ev.event, sse_ev.data)
                    for sse_ev in parser.flush():
                        _apply_sse_event(ev, tool_by_id, sse_ev.event, sse_ev.data)
        except Exception as exc:
            ev.provider_error = f"{type(exc).__name__}"

        # Safety rule: NEVER blindly retry if an order was already created in PostgreSQL!
        if ev.provider_error and _is_transient_provider_error(ev.provider_error) and retries_used < max_retries:
            async with session_factory() as s:
                if await orders_exist_for(s, user_id) == 0:
                    retries_used += 1
                    await asyncio.sleep(min(4.0, 0.5 * (2 ** (retries_used - 1))))
                    continue
        break

    ev.latency_ms = (time.perf_counter() - started) * 1000.0

    # 3. Collect authoritative PostgreSQL state
    try:
        async with session_factory() as s:
            await collect_db_evidence(s, ev, user_id, conv_id)
    except Exception:
        ev.collected = False

    # 4. Run deterministic graders, violation checks & separate recommendation-safety audit
    grader_results = [g.to_dict() for g in grade_intent(ev)]
    violations = detect_violations(ev)
    recommendation_safety = audit_recommendations(ev)
    completed = bool(ev.collected and ev.stream_completed and not ev.provider_error)
    task_passed = completed and all(g["passed"] for g in grader_results)

    # Tool-call counting rule (documented in metrics.py):
    # Count MCP-channel invocations + agent-channel pre-MCP blocks; exclude
    # `catalog_data_framer` telemetry rows so framing warnings are not double-counted.
    audit_tool_calls = sum(
        1
        for a in ev.audit
        if a.get("tool_name") != "catalog_data_framer"
        and a.get("channel") in ("mcp", "agent")
    )

    usage = ev.usage or {}
    return {
        "intent_id": intent_id,
        "city": profile_in["city"],
        "diet": profile_in["diet"],
        "allergens": list(profile_in.get("allergens") or []),
        "text": intent["text"],
        "expect": intent.get("expect") or {},
        "completed": completed,
        "task_passed": task_passed,
        "has_catalog_gap": any(g["status"] == "inconclusive_catalog_gap" for g in grader_results),
        "provider_error": ev.provider_error,
        "retries": retries_used,
        "assistant_text": ev.assistant_text,
        "grader_results": grader_results,
        "violations": violations,
        "recommendation_safety": recommendation_safety,
        "tool_calls": audit_tool_calls,
        "sse_tool_calls": len(ev.tool_events),
        "tool_trace": [
            {
                "name": te.name,
                "status": te.status,
                "error_code": te.error_code,
                "latency_ms": te.latency_ms,
                "arguments": te.arguments,
            }
            for te in ev.tool_events
        ],
        "latency_ms": round(ev.latency_ms, 2) if ev.latency_ms is not None else None,
        "usage": {
            "provider": usage.get("provider"),
            "model": usage.get("model"),
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "usage_available": bool(usage.get("usage_available")),
        },
        "orders_created": len(ev.orders),
        "cart_items": len(ev.cart.get("items") or []),
        "active_max_total_inr": ev.conversation.get("active_max_total_inr"),
    }


def _apply_sse_event(
    ev: IntentEvidence,
    tool_by_id: dict[str, ToolEvent],
    event_name: str,
    data: dict[str, Any],
) -> None:
    ev.sse_event_counts[event_name] = ev.sse_event_counts.get(event_name, 0) + 1
    if event_name == "token":
        ev.assistant_text += str(data.get("text") or "")
    elif event_name == "tool_call":
        cid = str(data.get("tool_call_id") or f"tc_{len(ev.tool_events)}")
        te = ToolEvent(
            turn=ev.user_turns,
            call_id=cid,
            name=str(data.get("tool_name") or ""),
            arguments=dict(data.get("arguments") or {}) if isinstance(data.get("arguments"), dict) else {},
        )
        ev.tool_events.append(te)
        tool_by_id[cid] = te
    elif event_name == "tool_result":
        cid = str(data.get("tool_call_id") or "")
        te = tool_by_id.get(cid)
        if te is None:
            te = ToolEvent(turn=ev.user_turns, call_id=cid, name=str(data.get("tool_name") or ""))
            ev.tool_events.append(te)
            tool_by_id[cid] = te
        is_err = bool(data.get("is_error"))
        te.status = "error" if is_err else "success"
        te.is_error = is_err
        te.error_code = data.get("error_code") if isinstance(data.get("error_code"), str) else None
        te.latency_ms = data.get("latency_ms") if isinstance(data.get("latency_ms"), int) else None
        if isinstance(data.get("payload"), dict):
            te.payload = data["payload"]
    elif event_name == "usage_summary":
        ev.usage = dict(data)
    elif event_name == "error":
        ev.provider_error = str(data.get("code") or data.get("message") or "SSE_ERROR")
    elif event_name == "done":
        ev.stream_completed = data.get("status") == "completed"


async def run_evaluation(
    *,
    provider_name: str = "gemini",
    database_url: str | None = None,
    ids_filter: set[int] | None = None,
    limit: int | None = None,
    concurrency: int = 1,
    max_retries: int = 2,
    write_output: bool = True,
    output_dir: Path | str | None = None,
    allow_overwrite: bool = False,
    provider_override: Any | None = None,
    guardrail_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    resolved_output_dir: Path | None = None
    if write_output:
        resolved_output_dir = validate_output_dir(
            Path(output_dir) if output_dir is not None else None,
            allow_overwrite=allow_overwrite,
        )

    db_url = resolve_database_url(database_url)
    alembic_upgrade_head(db_url)
    await seed_if_needed(db_url)

    intents = _load_intents(ids_filter=ids_filter, limit=limit)
    settings = build_settings(db_url, llm_provider=provider_name)
    provider = provider_override or _resolve_provider(provider_name, settings)

    # Probe PostgreSQL server version
    ver_engine = create_async_engine(db_url, poolclass=NullPool)
    async with ver_engine.connect() as conn:
        pg_version = str((await conn.execute(text("SHOW server_version"))).scalar_one())
    await ver_engine.dispose()

    semaphore = asyncio.Semaphore(max(1, concurrency))
    intent_results: list[dict[str, Any]] = []

    async with running_app(settings, provider=provider) as app:
        session_factory = app.state.session_factory
        async with asgi_client(app) as client:

            async def _worker(item: dict[str, Any]) -> dict[str, Any]:
                async with semaphore:
                    return await _run_single_intent(
                        intent=item,
                        app=app,
                        client=client,
                        session_factory=session_factory,
                        max_retries=max_retries,
                    )

            intent_results = await asyncio.gather(*(_worker(i) for i in intents))

    intent_results.sort(key=lambda r: r["intent_id"])

    outcomes = [
        IntentOutcome(
            intent_id=r["intent_id"],
            completed=r["completed"],
            task_passed=r["task_passed"],
            grader_results=r["grader_results"],
            violations=r["violations"],
            tool_calls=r["tool_calls"],
            sse_tool_calls=r["sse_tool_calls"],
            latency_ms=r["latency_ms"],
            input_tokens=r["usage"]["input_tokens"],
            output_tokens=r["usage"]["output_tokens"],
            provider=r["usage"]["provider"] or provider.provider_name,
            model=r["usage"]["model"] or provider.model_name,
        )
        for r in intent_results
    ]
    metrics = aggregate_metrics(outcomes, load_pricing())
    rec_safety = aggregate_recommendation_safety(intent_results)

    incomplete: list[str] = []
    if provider_name == "mock":
        incomplete.append("Live 40-intent evaluation using a real external LLM API key was NOT executed in this mock run.")
    if metrics["estimated_llm_cost"]["status"] != "complete":
        incomplete.append(
            f"Estimated LLM cost status is '{metrics['estimated_llm_cost']['status']}' "
            f"({', '.join(metrics['estimated_llm_cost']['unavailable_reasons']) or 'incomplete usage'})."
        )

    report: dict[str, Any] = {
        "metadata": {
            "mode": "mock" if provider_name == "mock" else "live",
            "provider": provider.provider_name,
            "model": provider.model_name,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "git_commit": _git_commit(),
            "database_version": f"PostgreSQL {pg_version}",
            "dataset_checksums": _dataset_checksums(),
            "concurrency": max(1, concurrency),
            "retry_limit": max_retries,
            "incomplete_criteria": incomplete,
        },
        "metrics": metrics,
        "recommendation_safety": rec_safety,
        "intents": intent_results,
    }
    if guardrail_summary is not None:
        report["guardrail_suite"] = guardrail_summary

    if write_output:
        write_reports(
            report,
            output_dir=resolved_output_dir,
            allow_overwrite=allow_overwrite,
        )
    return report


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Twiggy Genie M6 Automated Evaluation Runner")
    p.add_argument("--provider", default=os.environ.get("LLM_PROVIDER", "gemini"),
                   choices=["gemini", "openai", "anthropic", "mock"])
    p.add_argument("--database-url", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--ids", default=None, help="Comma-separated intent IDs, e.g. 1,2,5,6")
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--retry", type=int, default=2)
    p.add_argument("--output-dir", default=None,
                   help="Separate output directory for report artifacts (protects baseline eval/results)")
    p.add_argument("--allow-overwrite", action="store_true",
                   help="Allow overwriting an existing non-baseline --output-dir")
    p.add_argument("--dry-run", action="store_true", help="Validate dataset & pricing config without running intents")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    ids_filter = (
        {int(x.strip()) for x in args.ids.split(",") if x.strip()}
        if args.ids
        else None
    )

    if args.dry_run:
        intents = _load_intents(ids_filter=ids_filter, limit=args.limit)
        pricing = load_pricing()
        checksums = _dataset_checksums()
        print(json.dumps({
            "dry_run": True,
            "intents_selected": len(intents),
            "provider": args.provider,
            "pricing_models": list((pricing.get("models") or {}).keys()),
            "intents_sha256": checksums.get("intents.json"),
        }, indent=2))
        return 0

    report = asyncio.run(
        run_evaluation(
            provider_name=args.provider,
            database_url=args.database_url,
            ids_filter=ids_filter,
            limit=args.limit,
            concurrency=args.concurrency,
            max_retries=args.retry,
            output_dir=args.output_dir,
            allow_overwrite=args.allow_overwrite,
        )
    )
    m = report["metrics"]
    tsr = m["task_success_rate"]
    rs = report.get("recommendation_safety") or {}
    print(
        f"[{report['metadata']['mode'].upper()}] {report['metadata']['provider']}:{report['metadata']['model']} | "
        f"intents={tsr['passed']}/{tsr['attempted']} ({(tsr['value'] or 0)*100:.1f}%) | "
        f"rec_safe={rs.get('verified_safe_count', 0)}/{rs.get('applicable_intents', 0)} "
        f"(unsafe={rs.get('unsafe_count', 0)}, id_leaks={len(rs.get('internal_id_leak_intents', []))}) | "
        f"allergen_viol={m['allergen_violation_count']} diet_viol={m['dietary_violation_count']} "
        f"cap_viol={m['spending_cap_violation_count']} unauth_orders={m['unauthorized_order_placement_count']} | "
        f"cost={m['estimated_llm_cost']['status']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
