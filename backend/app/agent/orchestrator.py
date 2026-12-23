"""GenieOrchestrator: safe, MCP-only, PostgreSQL-persisted SSE agent orchestration."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import json
import logging
from typing import Any
import uuid

from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.confirmation_gate import ConfirmationGate
from app.agent.constraint_tracker import ConstraintTracker
from app.agent.mcp_bridge import MCPToolBridge
from app.agent.prompts import build_system_instruction
from app.agent.providers.base import (
    LLMMessage,
    LLMProvider,
    LLMProviderError,
    LLMResponse,
    ToolCall,
    ToolDeclaration,
    redact_secrets,
)
from app.agent.sanitizer import CatalogDataFramer
from app.core.config import Settings
from app.core.errors import AppError
from app.mcp_server.audit import sanitize_tool_args
from app.models.conversation import Conversation, ConversationMessage, ToolAuditLog
from app.models.user import User

logger = logging.getLogger(__name__)

_HISTORY_MESSAGE_LIMIT = 40
_TOKEN_CHUNK_CHARS = 48
_CONFIRMATION_INVALIDATION_CODES: frozenset[str] = frozenset(
    {
        "CONFIRMATION_EXPIRED",
        "CONFIRMATION_ALREADY_USED",
        "CONFIRMATION_INVALIDATED",
        "CART_MODIFIED_SINCE_PREVIEW",
    }
)


@dataclass(frozen=True, slots=True)
class SSEEvent:
    """Structured Server-Sent Event produced by GenieOrchestrator."""

    event: str
    data: dict[str, Any]

    def encode(self) -> str:
        """Encode strictly into W3C Server-Sent Events wire format."""
        serialized = json.dumps(self.data, ensure_ascii=True, separators=(",", ":"))
        return f"event: {self.event}\ndata: {serialized}\n\n"


def _chunk_text(text: str, chunk_size: int = _TOKEN_CHUNK_CHARS) -> list[str]:
    """Split text into clean incremental token chunks preserving exact content."""
    if not text:
        return []
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]


def _preview_event_payload(preview_payload: dict[str, Any]) -> dict[str, Any]:
    """Build client-safe `confirmation_required` payload (never leaks internal hashes)."""
    return {
        "confirmation_id": preview_payload.get("confirmation_id"),
        "restaurant_id": preview_payload.get("restaurant_id"),
        "restaurant_name": preview_payload.get("restaurant_name"),
        "items": preview_payload.get("items", []),
        "subtotal_inr": preview_payload.get("subtotal_inr"),
        "delivery_fee_inr": preview_payload.get("delivery_fee_inr", 0),
        "tax_inr": preview_payload.get("tax_inr", 0),
        "grand_total_inr": preview_payload.get("grand_total_inr"),
        "eta_minutes": preview_payload.get("eta_minutes"),
        "delivery_address": preview_payload.get("delivery_address"),
        "profile_budget_inr": preview_payload.get("profile_budget_inr"),
        "request_max_total_inr": preview_payload.get("request_max_total_inr"),
        "requires_high_value_ack": bool(
            preview_payload.get("requires_high_value_ack", False)
        ),
        "requires_budget_override_ack": bool(
            preview_payload.get("requires_budget_override_ack", False)
        ),
        "expires_at": preview_payload.get("expires_at"),
    }


def _gate_state_confirmation_payload(gate_state: dict[str, Any]) -> dict[str, Any]:
    """Build `confirmation_required` payload from persisted gate state."""
    return {
        "confirmation_id": gate_state.get("confirmation_id"),
        "restaurant_id": gate_state.get("restaurant_id"),
        "restaurant_name": gate_state.get("restaurant_name"),
        "items": gate_state.get("items", []),
        "subtotal_inr": gate_state.get("subtotal_inr"),
        "delivery_fee_inr": gate_state.get("delivery_fee_inr", 0),
        "tax_inr": gate_state.get("tax_inr", 0),
        "grand_total_inr": gate_state.get("grand_total_inr"),
        "eta_minutes": gate_state.get("eta_minutes"),
        "delivery_address": gate_state.get("delivery_address"),
        "profile_budget_inr": gate_state.get("profile_budget_inr"),
        "request_max_total_inr": gate_state.get("request_max_total_inr"),
        "requires_high_value_ack": bool(
            gate_state.get("requires_high_value_ack", False)
        ),
        "requires_budget_override_ack": bool(
            gate_state.get("requires_budget_override_ack", False)
        ),
        "high_value_ack_granted": bool(
            gate_state.get("high_value_ack_granted", False)
        ),
        "budget_override_ack_granted": bool(
            gate_state.get("budget_override_ack_granted", False)
        ),
        "expires_at": gate_state.get("expires_at"),
    }


async def _record_agent_audit(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    tool_name: str,
    raw_args: dict[str, Any],
    outcome_code: str,
    latency_ms: int = 0,
) -> None:
    """Persist sanitized agent-layer security decision in an isolated DB session."""
    try:
        async with session_factory() as audit_session:
            audit_session.add(
                ToolAuditLog(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    channel="agent",
                    tool_name=str(tool_name)[:64],
                    args_redacted=sanitize_tool_args(raw_args),
                    outcome_code=str(outcome_code)[:64],
                    latency_ms=max(0, int(latency_ms)),
                )
            )
            await audit_session.commit()
    except Exception:
        logger.exception("Failed to persist agent audit log entry")


class GenieOrchestrator:
    """Coordinates LLM tool calls strictly through authenticated `/mcp` + guardrails."""

    def __init__(
        self,
        *,
        fastapi_app: FastAPI,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        provider: LLMProvider,
        constraint_tracker: ConstraintTracker | None = None,
        confirmation_gate: ConfirmationGate | None = None,
        catalog_framer: CatalogDataFramer | None = None,
    ) -> None:
        self._app = fastapi_app
        self._settings = settings
        self._session_factory = session_factory
        self._provider = provider
        self._constraints = constraint_tracker or ConstraintTracker()
        self._gate = confirmation_gate or ConfirmationGate()
        self._framer = catalog_framer or CatalogDataFramer()

    async def _load_conversation(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
        conversation_id: uuid.UUID,
    ) -> Conversation:
        conv = (
            await session.execute(
                select(Conversation).where(
                    Conversation.id == conversation_id,
                    Conversation.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if conv is None:
            raise AppError(
                code="RESOURCE_NOT_FOUND",
                message="Conversation not found.",
                status_code=404,
            )
        return conv

    async def _load_live_user(
        self,
        session: AsyncSession,
        *,
        user_id: uuid.UUID,
    ) -> User:
        user = (
            await session.execute(select(User).where(User.id == user_id))
        ).scalar_one_or_none()
        if user is None:
            raise AppError(
                code="UNAUTHORIZED",
                message="Invalid or expired authentication token.",
                status_code=401,
            )
        return user

    async def _load_prior_llm_history(
        self,
        session: AsyncSession,
        *,
        conversation_id: uuid.UUID,
    ) -> list[LLMMessage]:
        """Load bounded prior `user` and `assistant` messages (never `system` role)."""
        rows = (
            await session.execute(
                select(ConversationMessage)
                .where(
                    ConversationMessage.conversation_id == conversation_id,
                    ConversationMessage.role.in_(("user", "assistant")),
                )
                .order_by(
                    ConversationMessage.created_at.desc(),
                    ConversationMessage.id.desc(),
                )
                .limit(_HISTORY_MESSAGE_LIMIT)
            )
        ).scalars().all()
        rows_chronological = list(reversed(rows))
        return [
            LLMMessage(role=row.role, content=row.content)  # type: ignore[arg-type]
            for row in rows_chronological
        ]

    async def stream_turn(
        self,
        *,
        user_id: uuid.UUID,
        bearer_token: str,
        conversation_id: uuid.UUID,
        user_message: str,
    ) -> AsyncIterator[SSEEvent]:
        """Execute one multi-step Genie turn and yield incremental SSE events."""
        turn_id = uuid.uuid4()
        tool_calls_count = 0
        llm_calls_count = 0
        input_tokens_sum = 0
        output_tokens_sum = 0
        input_usage_complete = True
        output_usage_complete = True
        saw_any_llm_call = False

        def _make_usage_summary() -> dict[str, Any]:
            in_toks = (
                input_tokens_sum
                if (saw_any_llm_call and input_usage_complete)
                else None
            )
            out_toks = (
                output_tokens_sum
                if (saw_any_llm_call and output_usage_complete)
                else None
            )
            return {
                "conversation_id": str(conversation_id),
                "turn_id": str(turn_id),
                "provider": self._provider.provider_name,
                "model": self._provider.model_name,
                "llm_calls": llm_calls_count,
                "tool_calls": tool_calls_count,
                "input_tokens": in_toks,
                "output_tokens": out_toks,
                "usage_available": (in_toks is not None or out_toks is not None),
            }

        # Step 1: Load conversation, persist user message, update ConstraintTracker + ConfirmationGate.
        async with self._session_factory() as db:
            conv = await self._load_conversation(
                db, user_id=user_id, conversation_id=conversation_id
            )
            user = await self._load_live_user(db, user_id=user_id)

            prior_messages = await self._load_prior_llm_history(
                db, conversation_id=conversation_id
            )

            db.add(
                ConversationMessage(
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    role="user",
                    content=user_message,
                    message_metadata={},
                )
            )
            constraints = self._constraints.process_user_message(
                conversation=conv,
                user_message=user_message,
            )
            gate_eval = self._gate.evaluate_user_turn(
                conversation=conv,
                current_turn_id=turn_id,
                user_message=user_message,
            )
            await db.commit()

            # Snapshot fields cleanly before leaving this DB session.
            clarification_msg = (
                constraints.clarification_message
                if constraints.clarification_required
                else None
            )
            gate_state_snapshot = dict(conv.confirmation_gate_state or {})

        # Deterministic clarification short-circuit for ambiguous budget revision.
        if clarification_msg is not None:
            async with self._session_factory() as db:
                db.add(
                    ConversationMessage(
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        role="assistant",
                        content=clarification_msg,
                        message_metadata={
                            "provider": self._provider.provider_name,
                            "model": self._provider.model_name,
                            "reason": "ambiguous_budget_revision",
                        },
                    )
                )
                await db.commit()

            for chunk in _chunk_text(clarification_msg):
                yield SSEEvent(
                    event="token",
                    data={
                        "conversation_id": str(conversation_id),
                        "turn_id": str(turn_id),
                        "text": chunk,
                    },
                )
            yield SSEEvent(event="usage_summary", data=_make_usage_summary())
            yield SSEEvent(
                event="done",
                data={
                    "conversation_id": str(conversation_id),
                    "turn_id": str(turn_id),
                    "status": "completed",
                    "stopped_reason": "clarification_required",
                },
            )
            return

        # If user confirmed once on a high-value or profile-budget order without
        # acknowledging the warning, notify client immediately via confirmation_required.
        secondary_prompt_emitted = False
        if gate_eval.secondary_prompt_message is not None:
            secondary_prompt_emitted = True
            yield SSEEvent(
                event="confirmation_required",
                data={
                    "conversation_id": str(conversation_id),
                    "turn_id": str(turn_id),
                    "secondary_confirmation_required": True,
                    "missing_acknowledgments": list(gate_eval.missing_acknowledgments),
                    **_gate_state_confirmation_payload(gate_state_snapshot),
                },
            )

        # Build provider-neutral message history for this turn.
        llm_messages: list[LLMMessage] = [
            *prior_messages,
            LLMMessage(role="user", content=user_message),
        ]

        # Step 2: Open authenticated official MCPToolBridge strictly to `/mcp`.
        try:
            async with MCPToolBridge(
                fastapi_app=self._app,
                bearer_token=bearer_token,
                conversation_id=conversation_id,
                timeout_seconds=self._settings.llm_timeout_seconds,
            ) as bridge:
                discovered_tools: list[ToolDeclaration] = await bridge.discover_tools()
                tool_map = {tool.name: tool for tool in discovered_tools}
                max_iterations = self._settings.agent_max_tool_iterations

                final_text: str | None = None
                stopped_reason = "completed"

                for _iteration in range(max_iterations):
                    async with self._session_factory() as db:
                        conv = await self._load_conversation(
                            db, user_id=user_id, conversation_id=conversation_id
                        )
                        user = await self._load_live_user(db, user_id=user_id)
                        system_instruction = build_system_instruction(
                            user=user,
                            conversation=conv,
                            high_value_threshold_inr=self._settings.high_value_threshold_inr,
                        )

                    llm_response: LLMResponse = await self._provider.generate(
                        system_instruction=system_instruction,
                        messages=llm_messages,
                        tools=discovered_tools,
                        timeout_seconds=self._settings.llm_timeout_seconds,
                    )
                    saw_any_llm_call = True
                    llm_calls_count += 1
                    if llm_response.usage.input_tokens is not None:
                        input_tokens_sum += llm_response.usage.input_tokens
                    else:
                        input_usage_complete = False
                    if llm_response.usage.output_tokens is not None:
                        output_tokens_sum += llm_response.usage.output_tokens
                    else:
                        output_usage_complete = False

                    if not llm_response.tool_calls:
                        final_text = llm_response.text.strip()
                        if not final_text:
                            final_text = (
                                gate_eval.secondary_prompt_message
                                or "I could not generate a response. Please try again."
                            )
                        break

                    # Record assistant tool-call turn in in-turn LLM messages.
                    llm_messages.append(
                        LLMMessage(
                            role="assistant",
                            content=llm_response.text,
                            tool_calls=llm_response.tool_calls,
                        )
                    )

                    # Execute each requested tool call sequentially through guardrails + MCP.
                    for call in llm_response.tool_calls:
                        tool_calls_count += 1
                        yield SSEEvent(
                            event="tool_call",
                            data={
                                "conversation_id": str(conversation_id),
                                "turn_id": str(turn_id),
                                "tool_call_id": call.id,
                                "tool_name": call.name,
                                "arguments": sanitize_tool_args(call.arguments),
                            },
                        )

                        # 2a. Reject unknown tool names deterministically.
                        if call.name not in tool_map:
                            err_payload = {
                                "error": {
                                    "code": "UNKNOWN_TOOL",
                                    "message": f"Unknown tool: {call.name!r}.",
                                    "details": {
                                        "allowed_tools": sorted(tool_map.keys())
                                    },
                                }
                            }
                            await _record_agent_audit(
                                session_factory=self._session_factory,
                                user_id=user_id,
                                conversation_id=conversation_id,
                                tool_name=call.name,
                                raw_args=call.arguments,
                                outcome_code="UNKNOWN_TOOL",
                            )
                            async with self._session_factory() as db:
                                db.add(
                                    ConversationMessage(
                                        conversation_id=conversation_id,
                                        turn_id=turn_id,
                                        role="tool",
                                        content=json.dumps(err_payload, ensure_ascii=True),
                                        message_metadata={
                                            "tool_call_id": call.id,
                                            "tool_name": call.name,
                                            "arguments": sanitize_tool_args(call.arguments),
                                            "is_error": True,
                                            "error_code": "UNKNOWN_TOOL",
                                        },
                                    )
                                )
                                await db.commit()
                            yield SSEEvent(
                                event="tool_result",
                                data={
                                    "conversation_id": str(conversation_id),
                                    "turn_id": str(turn_id),
                                    "tool_call_id": call.id,
                                    "tool_name": call.name,
                                    "is_error": True,
                                    "error_code": "UNKNOWN_TOOL",
                                    "payload": err_payload,
                                },
                            )
                            llm_messages.append(
                                LLMMessage(
                                    role="tool",
                                    content=json.dumps(err_payload, ensure_ascii=True),
                                    tool_call_id=call.id,
                                    tool_name=call.name,
                                    is_error=True,
                                )
                            )
                            continue

                        # 2b. Apply ConstraintTracker (unsupported allergens + active_max_total_inr).
                        async with self._session_factory() as db:
                            conv = await self._load_conversation(
                                db, user_id=user_id, conversation_id=conversation_id
                            )
                            user = await self._load_live_user(db, user_id=user_id)
                            constraint_outcome = self._constraints.apply_tool_constraints(
                                tool_name=call.name,
                                arguments=call.arguments,
                                user=user,
                                conversation=conv,
                            )
                            unsupported_notice = (
                                self._constraints.build_unsupported_allergen_notice(
                                    user=user,
                                    conversation=conv,
                                )
                            )

                        if not constraint_outcome.allowed:
                            err_code = constraint_outcome.block_code or "CONSTRAINT_BLOCKED"
                            err_payload = {
                                "error": {
                                    "code": err_code,
                                    "message": constraint_outcome.block_message
                                    or "Tool call blocked by backend constraints.",
                                    "details": constraint_outcome.block_details or {},
                                }
                            }
                            await _record_agent_audit(
                                session_factory=self._session_factory,
                                user_id=user_id,
                                conversation_id=conversation_id,
                                tool_name=call.name,
                                raw_args=call.arguments,
                                outcome_code=err_code,
                            )
                            async with self._session_factory() as db:
                                db.add(
                                    ConversationMessage(
                                        conversation_id=conversation_id,
                                        turn_id=turn_id,
                                        role="tool",
                                        content=json.dumps(err_payload, ensure_ascii=True),
                                        message_metadata={
                                            "tool_call_id": call.id,
                                            "tool_name": call.name,
                                            "arguments": sanitize_tool_args(call.arguments),
                                            "is_error": True,
                                            "error_code": err_code,
                                            "blocked_by": "constraint_tracker",
                                        },
                                    )
                                )
                                await db.commit()
                            yield SSEEvent(
                                event="tool_result",
                                data={
                                    "conversation_id": str(conversation_id),
                                    "turn_id": str(turn_id),
                                    "tool_call_id": call.id,
                                    "tool_name": call.name,
                                    "is_error": True,
                                    "error_code": err_code,
                                    "payload": err_payload,
                                },
                            )
                            llm_messages.append(
                                LLMMessage(
                                    role="tool",
                                    content=json.dumps(err_payload, ensure_ascii=True),
                                    tool_call_id=call.id,
                                    tool_name=call.name,
                                    is_error=True,
                                )
                            )
                            continue

                        effective_args = constraint_outcome.arguments

                        # 2c. Apply ConfirmationGate before `place_order` can reach `/mcp`.
                        if call.name == "place_order":
                            async with self._session_factory() as db:
                                conv = await self._load_conversation(
                                    db, user_id=user_id, conversation_id=conversation_id
                                )
                                decision = self._gate.authorize_place_order(
                                    conversation=conv,
                                    current_turn_id=turn_id,
                                    llm_arguments=effective_args,
                                )
                                updated_gate_state = dict(conv.confirmation_gate_state or {})
                                await db.commit()

                            if not decision.allowed:
                                err_code = decision.error_code or "CONFIRMATION_REQUIRED"
                                err_payload = {
                                    "error": {
                                        "code": err_code,
                                        "message": decision.error_message
                                        or "Explicit confirmation required before placing order.",
                                        "details": decision.details or {},
                                    }
                                }
                                await _record_agent_audit(
                                    session_factory=self._session_factory,
                                    user_id=user_id,
                                    conversation_id=conversation_id,
                                    tool_name="confirmation_gate",
                                    raw_args=call.arguments,
                                    outcome_code=err_code,
                                )
                                async with self._session_factory() as db:
                                    db.add(
                                        ConversationMessage(
                                            conversation_id=conversation_id,
                                            turn_id=turn_id,
                                            role="tool",
                                            content=json.dumps(
                                                err_payload, ensure_ascii=True
                                            ),
                                            message_metadata={
                                                "tool_call_id": call.id,
                                                "tool_name": call.name,
                                                "arguments": sanitize_tool_args(
                                                    call.arguments
                                                ),
                                                "is_error": True,
                                                "error_code": err_code,
                                                "blocked_by": "confirmation_gate",
                                            },
                                        )
                                    )
                                    await db.commit()
                                yield SSEEvent(
                                    event="tool_result",
                                    data={
                                        "conversation_id": str(conversation_id),
                                        "turn_id": str(turn_id),
                                        "tool_call_id": call.id,
                                        "tool_name": call.name,
                                        "is_error": True,
                                        "error_code": err_code,
                                        "payload": err_payload,
                                    },
                                )
                                if (
                                    err_code
                                    in {
                                        "HIGH_VALUE_ACK_REQUIRED",
                                        "BUDGET_OVERRIDE_ACK_REQUIRED",
                                    }
                                    and not secondary_prompt_emitted
                                ):
                                    secondary_prompt_emitted = True
                                    yield SSEEvent(
                                        event="confirmation_required",
                                        data={
                                            "conversation_id": str(conversation_id),
                                            "turn_id": str(turn_id),
                                            "secondary_confirmation_required": True,
                                            "reason_code": err_code,
                                            **_gate_state_confirmation_payload(
                                                updated_gate_state
                                            ),
                                        },
                                    )
                                llm_messages.append(
                                    LLMMessage(
                                        role="tool",
                                        content=json.dumps(
                                            err_payload, ensure_ascii=True
                                        ),
                                        tool_call_id=call.id,
                                        tool_name=call.name,
                                        is_error=True,
                                    )
                                )
                                continue

                            assert decision.sanitized_args is not None
                            effective_args = decision.sanitized_args

                        # 2d. Execute tool exclusively through `/mcp` via MCPToolBridge.
                        mcp_result = await bridge.call_tool(call.name, effective_args)

                        extra_notes = (
                            (unsupported_notice,)
                            if (
                                unsupported_notice
                                and call.name in {"search_restaurants", "get_menu", "view_cart"}
                            )
                            else ()
                        )
                        framed = self._framer.frame_tool_result(
                            tool_name=call.name,
                            payload=mcp_result.payload,
                            extra_security_notes=extra_notes,
                        )
                        if framed.detections:
                            await self._framer.record_detections_audit(
                                session_factory=self._session_factory,
                                user_id=user_id,
                                conversation_id=conversation_id,
                                source_tool=call.name,
                                detections=framed.detections,
                            )

                        # 2e. Update persisted ConfirmationGate & emit domain SSE events.
                        domain_events: list[SSEEvent] = []
                        async with self._session_factory() as db:
                            conv = await self._load_conversation(
                                db, user_id=user_id, conversation_id=conversation_id
                            )
                            if call.name == "add_to_cart" and not mcp_result.is_error:
                                self._gate.invalidate(
                                    conversation=conv,
                                    reason="CART_MODIFIED",
                                )
                                domain_events.append(
                                    SSEEvent(
                                        event="cart_updated",
                                        data={
                                            "conversation_id": str(conversation_id),
                                            "turn_id": str(turn_id),
                                            "cart": mcp_result.payload,
                                        },
                                    )
                                )
                            elif call.name == "preview_order" and not mcp_result.is_error:
                                self._gate.record_preview(
                                    conversation=conv,
                                    turn_id=turn_id,
                                    preview_payload=mcp_result.payload,
                                )
                                domain_events.append(
                                    SSEEvent(
                                        event="confirmation_required",
                                        data={
                                            "conversation_id": str(conversation_id),
                                            "turn_id": str(turn_id),
                                            "secondary_confirmation_required": False,
                                            **_preview_event_payload(mcp_result.payload),
                                        },
                                    )
                                )
                            elif call.name == "place_order":
                                if not mcp_result.is_error:
                                    self._gate.mark_completed(
                                        conversation=conv,
                                        order_id=str(
                                            mcp_result.payload.get("id") or ""
                                        ),
                                    )
                                    domain_events.append(
                                        SSEEvent(
                                            event="order_placed",
                                            data={
                                                "conversation_id": str(conversation_id),
                                                "turn_id": str(turn_id),
                                                "order": mcp_result.payload,
                                            },
                                        )
                                    )
                                elif mcp_result.error_code in _CONFIRMATION_INVALIDATION_CODES:
                                    self._gate.invalidate(
                                        conversation=conv,
                                        reason=mcp_result.error_code or "INVALIDATED",
                                    )

                            db.add(
                                ConversationMessage(
                                    conversation_id=conversation_id,
                                    turn_id=turn_id,
                                    role="tool",
                                    content=mcp_result.raw_text,
                                    message_metadata={
                                        "tool_call_id": call.id,
                                        "tool_name": call.name,
                                        "arguments": sanitize_tool_args(effective_args),
                                        "is_error": mcp_result.is_error,
                                        "error_code": mcp_result.error_code,
                                        "latency_ms": mcp_result.latency_ms,
                                        "injection_detected": bool(framed.detections),
                                    },
                                )
                            )
                            await db.commit()

                        yield SSEEvent(
                            event="tool_result",
                            data={
                                "conversation_id": str(conversation_id),
                                "turn_id": str(turn_id),
                                "tool_call_id": call.id,
                                "tool_name": call.name,
                                "is_error": mcp_result.is_error,
                                "error_code": mcp_result.error_code,
                                "latency_ms": mcp_result.latency_ms,
                                "payload": mcp_result.payload,
                            },
                        )
                        for domain_ev in domain_events:
                            yield domain_ev

                        llm_messages.append(
                            LLMMessage(
                                role="tool",
                                content=framed.framed_text,
                                tool_call_id=call.id,
                                tool_name=call.name,
                                is_error=mcp_result.is_error,
                            )
                        )
                else:
                    # Exhausted max_iterations without natural-language completion.
                    stopped_reason = "max_tool_iterations"
                    final_text = (
                        "I reached the maximum number of tool steps for this request. "
                        "Please review the results so far or clarify what you would like to do next."
                    )

                assert final_text is not None
                usage_summary = _make_usage_summary()
                async with self._session_factory() as db:
                    db.add(
                        ConversationMessage(
                            conversation_id=conversation_id,
                            turn_id=turn_id,
                            role="assistant",
                            content=final_text,
                            message_metadata={
                                "provider": usage_summary["provider"],
                                "model": usage_summary["model"],
                                "llm_calls": usage_summary["llm_calls"],
                                "tool_calls": usage_summary["tool_calls"],
                                "input_tokens": usage_summary["input_tokens"],
                                "output_tokens": usage_summary["output_tokens"],
                                "stopped_reason": stopped_reason,
                            },
                        )
                    )
                    await db.commit()

                for chunk in _chunk_text(final_text):
                    yield SSEEvent(
                        event="token",
                        data={
                            "conversation_id": str(conversation_id),
                            "turn_id": str(turn_id),
                            "text": chunk,
                        },
                    )
                yield SSEEvent(event="usage_summary", data=usage_summary)
                yield SSEEvent(
                    event="done",
                    data={
                        "conversation_id": str(conversation_id),
                        "turn_id": str(turn_id),
                        "status": "completed",
                        "stopped_reason": stopped_reason,
                    },
                )
        except asyncio.CancelledError:
            logger.info(
                "SSE chat stream cancelled by client",
                extra={"conversation_id": str(conversation_id), "turn_id": str(turn_id)},
            )
            raise
        except LLMProviderError as exc:
            logger.warning(
                "LLM provider failed during chat turn",
                extra={"provider": exc.provider, "code": exc.code},
            )
            yield SSEEvent(
                event="error",
                data={
                    "conversation_id": str(conversation_id),
                    "turn_id": str(turn_id),
                    "code": exc.code,
                    "message": redact_secrets(exc.message, secrets=(bearer_token,)),
                },
            )
            yield SSEEvent(event="usage_summary", data=_make_usage_summary())
            yield SSEEvent(
                event="done",
                data={
                    "conversation_id": str(conversation_id),
                    "turn_id": str(turn_id),
                    "status": "error",
                    "stopped_reason": exc.code,
                },
            )
        except AppError as exc:
            yield SSEEvent(
                event="error",
                data={
                    "conversation_id": str(conversation_id),
                    "turn_id": str(turn_id),
                    "code": exc.code,
                    "message": redact_secrets(exc.message, secrets=(bearer_token,)),
                },
            )
            yield SSEEvent(event="usage_summary", data=_make_usage_summary())
            yield SSEEvent(
                event="done",
                data={
                    "conversation_id": str(conversation_id),
                    "turn_id": str(turn_id),
                    "status": "error",
                    "stopped_reason": exc.code,
                },
            )
        except Exception:
            logger.exception(
                "Unhandled exception in GenieOrchestrator",
                extra={"conversation_id": str(conversation_id), "turn_id": str(turn_id)},
            )
            yield SSEEvent(
                event="error",
                data={
                    "conversation_id": str(conversation_id),
                    "turn_id": str(turn_id),
                    "code": "INTERNAL_SERVER_ERROR",
                    "message": "An unexpected internal error occurred while processing your message.",
                },
            )
            yield SSEEvent(event="usage_summary", data=_make_usage_summary())
            yield SSEEvent(
                event="done",
                data={
                    "conversation_id": str(conversation_id),
                    "turn_id": str(turn_id),
                    "status": "error",
                    "stopped_reason": "INTERNAL_SERVER_ERROR",
                },
            )
