"""Sanitized, failure-isolated audit logging into PostgreSQL `tool_audit_logs`.

Every MCP tool invocation (success, validation error, domain safety rejection,
or unknown tool call) records a sanitized audit entry in its OWN short-lived
database session so an audit persistence failure can never roll back or alter a
completed commerce/order transaction.
"""

import logging
import math
from typing import Any
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import redact_log_text
from app.models.conversation import ToolAuditLog

logger = logging.getLogger(__name__)

_REDACTED_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "token",
        "access_token",
        "bearer",
        "password",
        "password_hash",
        "secret",
        "jwt_secret",
        "api_key",
        "cookie",
        "address_line",
        "delivery_address",
        "email",
        "phone",
        "full_name",
        "cart_snapshot_hash",
        "snapshot_hash",
    }
)

_MAX_STRING_LEN = 120
_MAX_COLLECTION_ITEMS = 20
_MAX_DEPTH = 2


def sanitize_tool_args(raw_args: Any, *, _depth: int = 0) -> dict[str, Any]:
    """Produce a bounded, JSONB-safe, secret-redacted dict of tool arguments."""
    if not isinstance(raw_args, dict):
        return {"_raw_type": type(raw_args).__name__}

    sanitized: dict[str, Any] = {}
    for idx, (key, val) in enumerate(raw_args.items()):
        if idx >= _MAX_COLLECTION_ITEMS:
            sanitized["_truncated_keys"] = len(raw_args) - _MAX_COLLECTION_ITEMS
            break
        key_str = str(key)[:64]
        lowered = key_str.lower()
        if any(sensitive in lowered for sensitive in _REDACTED_KEYS):
            sanitized[key_str] = "[REDACTED]"
            continue
        sanitized[key_str] = _sanitize_value(val, depth=_depth + 1)
    return sanitized


def _sanitize_value(value: Any, *, depth: int) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        scrubbed = redact_log_text(value)
        if len(scrubbed) > _MAX_STRING_LEN:
            return scrubbed[:_MAX_STRING_LEN] + "...[truncated]"
        return scrubbed
    if depth >= _MAX_DEPTH:
        return f"<{type(value).__name__}>"
    if isinstance(value, dict):
        return sanitize_tool_args(value, _depth=depth)
    if isinstance(value, (list, tuple)):
        clipped = [
            _sanitize_value(item, depth=depth + 1)
            for item in value[:_MAX_COLLECTION_ITEMS]
        ]
        if len(value) > _MAX_COLLECTION_ITEMS:
            clipped.append(f"...+{len(value) - _MAX_COLLECTION_ITEMS} more")
        return clipped
    return redact_log_text(str(value))[:_MAX_STRING_LEN]


async def record_mcp_tool_audit(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: uuid.UUID | None,
    conversation_id: uuid.UUID | None,
    tool_name: str,
    raw_args: Any,
    outcome_code: str,
    latency_ms: int,
) -> None:
    """Persist an MCP tool audit entry in an isolated DB session (never fails caller)."""
    safe_tool_name = str(tool_name)[:64] or "<empty>"
    safe_outcome = str(outcome_code)[:64] or "UNKNOWN"
    safe_latency = max(0, int(latency_ms))
    safe_args = sanitize_tool_args(raw_args)

    try:
        async with session_factory() as audit_session:
            audit_session.add(
                ToolAuditLog(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    channel="mcp",
                    tool_name=safe_tool_name,
                    args_redacted=safe_args,
                    outcome_code=safe_outcome,
                    latency_ms=safe_latency,
                )
            )
            await audit_session.commit()
    except Exception:
        logger.exception(
            "Failed to persist MCP tool_audit_logs entry (domain outcome unaffected)",
            extra={
                "tool_name": safe_tool_name,
                "outcome_code": safe_outcome,
            },
        )
