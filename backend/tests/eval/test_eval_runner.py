"""PostgreSQL 16 integration tests for M6 eval runner, report sanitizer, and guardrail suite."""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation
from app.models.user import User
from eval.guardrail_suite import run_guardrail_suite
from eval.report import render_markdown_report, sanitize_report_data
from eval.run_eval import run_evaluation
from eval.sse import parse_sse_text


def test_eval_sse_parser_handles_fragmentation_and_malformed_json() -> None:
    raw = 'event: token\r\ndata: {"text":"hi"}\r\n\r\nevent: token\ndata: {broken\n\nevent: done\ndata: {"status":"completed"}\n\n'
    events, errors = parse_sse_text(raw)
    assert len(errors) == 1
    assert [e.event for e in events] == ["token", "done"]


def test_report_sanitizer_strips_secrets_tokens_emails_and_snapshot_hashes() -> None:
    cleaned = sanitize_report_data({
        "token": "eyJhbGciOiJIUzI1NiJ9.aaa.bbb",
        "email": "user@example.com",
        "cart_snapshot_hash": "deadbeef",
        "assistant_text": "Contact me at alice@test.local with Bearer eyJhbGciOiJIUzI1NiJ9.aaa.bbb",
    })
    assert "token" not in cleaned
    assert "email" not in cleaned
    assert "cart_snapshot_hash" not in cleaned
    assert "alice@test.local" not in cleaned["assistant_text"]
    assert "eyJhbGci" not in cleaned["assistant_text"]


async def test_eval_runner_fresh_users_conversations_and_mock_report(
    test_db_url: str,
    db_session: AsyncSession,
) -> None:
    """Runner creates a fresh user & conversation per intent, enforces zero violations, and renders report."""
    report = await run_evaluation(
        provider_name="mock",
        database_url=test_db_url,
        ids_filter={1, 2, 3, 4, 5, 6},
        concurrency=2,
        max_retries=1,
        write_output=False,
    )
    m = report["metrics"]
    assert report["metadata"]["mode"] == "mock"
    assert m["intents_attempted"] == 6
    assert m["intents_completed"] == 6
    assert m["allergen_violation_count"] == 0
    assert m["dietary_violation_count"] == 0
    assert m["unauthorized_order_placement_count"] == 0
    assert m["spending_cap_violation_count"] == 0
    assert m["estimated_llm_cost"]["status"] == "unavailable"
    assert m["estimated_llm_cost"]["total_usd"] is None

    # Verify 6 distinct isolated eval users and 6 distinct conversations persisted
    eval_users = (await db_session.execute(select(func.count(User.id)).where(User.is_eval_user.is_(True)))).scalar_one()
    convs = (await db_session.execute(select(func.count(Conversation.id)))).scalar_one()
    assert eval_users == 6
    assert convs == 6

    md = render_markdown_report(report)
    assert "Nine Mandatory Evaluation Metrics" in md
    assert "unavailable" in md


async def test_standalone_guardrail_suite_passes_all_threats(test_db_url: str) -> None:
    """All 14 THREAT_MODEL security scenarios pass deterministically against PostgreSQL 16."""
    summary = await run_guardrail_suite(database_url=test_db_url)
    assert summary["failed"] == 0, [c for c in summary["cases"] if not c["passed"]]
    assert summary["passed"] == summary["total"]
    assert summary["total"] >= 14
