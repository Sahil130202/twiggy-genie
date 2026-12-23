"""ASGI security middleware protecting `/mcp` before Streamable HTTP dispatch.

Enforces on EVERY HTTP request to `/mcp`:
1. Trusted-proxy-aware client IP extraction & per-IP sliding-window rate limit (429).
2. Mandatory `Authorization: Bearer <token>` HS256 JWT verification AND live
   PostgreSQL `User` existence check (401) using M1 `extract_bearer_token` +
   `resolve_authenticated_user`. Accepts both login JWTs and `/api/eval/token` JWTs.
3. Per-user sliding-window rate limit (429).
4. Strict bounded 64 KB (`mcp_max_body_bytes`) body-size enforcement (413) on both
   `Content-Length` and chunked/streaming bodies without unbounded buffering.
5. Strict JSON parsing on non-empty POST bodies rejecting malformed JSON and
   non-standard `NaN`/`Infinity`/`-Infinity` constants (400).
6. Isolated request-scoped `ContextVar` binding with guaranteed `finally` reset.
"""

import json
import logging
from typing import Any

from fastapi import FastAPI, status
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sqlalchemy import select
from starlette.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send
import uuid

from app.core.errors import AppError
from app.core.security import extract_bearer_token, resolve_authenticated_user
from app.mcp_server.context import (
    MCPRequestContext,
    reset_mcp_context,
    set_mcp_context,
)
from app.models.conversation import Conversation

logger = logging.getLogger(__name__)


def _get_header(scope: Scope, target_name: bytes) -> str | None:
    """Case-insensitively fetch a single HTTP header value from ASGI scope."""
    for raw_name, raw_val in scope.get("headers", ()):
        if raw_name.lower() == target_name:
            try:
                return raw_val.decode("latin-1")
            except UnicodeDecodeError:
                return None
    return None


def _get_client_ip_from_scope(
    scope: Scope,
    trusted_proxy_ips: frozenset[str],
) -> str:
    """Resolve client IP from ASGI scope without trusting arbitrary X-Forwarded-For."""
    client = scope.get("client")
    peer_ip = client[0] if client and client[0] else "unknown"
    if peer_ip not in trusted_proxy_ips:
        return peer_ip

    xff = _get_header(scope, b"x-forwarded-for") or ""
    if not xff:
        return peer_ip

    hops = [part.strip() for part in xff.split(",") if part.strip()]
    for hop in reversed(hops):
        if hop not in trusted_proxy_ips:
            return hop
    return hops[0] if hops else peer_ip


def _reject_non_finite_json_constant(constant: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {constant}")


async def _send_json_error(
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> None:
    response = JSONResponse(
        status_code=status_code,
        headers=headers or {},
        content={
            "error": {
                "code": code,
                "message": message,
                "details": details or {},
            }
        },
    )
    await response(scope, receive, send)


class MCPSecurityASGIApp:
    """ASGI endpoint mounting `/mcp` behind auth, rate-limit, size-cap, and ContextVar."""

    def __init__(
        self,
        *,
        fastapi_app: FastAPI,
        session_manager: StreamableHTTPSessionManager,
    ) -> None:
        self._app = fastapi_app
        self._session_manager = session_manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return

        settings = self._app.state.settings
        session_factory = self._app.state.session_factory
        rate_limiter = self._app.state.mcp_rate_limiter

        # 1. Per-IP rate limit (trusted-proxy aware).
        client_ip = _get_client_ip_from_scope(scope, settings.trusted_proxy_ips_set)
        try:
            rate_limiter.check_or_raise(f"mcp:ip:{client_ip}")
        except AppError as exc:
            await _send_json_error(
                scope,
                receive,
                send,
                status_code=exc.status_code,
                code=exc.code,
                message=exc.message,
                details=exc.details,
                headers=exc.headers,
            )
            return

        # 2. Mandatory Bearer JWT authentication + live PostgreSQL user verification.
        auth_header = _get_header(scope, b"authorization")
        try:
            bearer_token = extract_bearer_token(auth_header)
            async with session_factory() as auth_session:
                user = await resolve_authenticated_user(
                    bearer_token,
                    auth_session,
                    settings,
                )
        except AppError as exc:
            await _send_json_error(
                scope,
                receive,
                send,
                status_code=exc.status_code,
                code=exc.code,
                message=exc.message,
                details=exc.details,
                headers=exc.headers,
            )
            return

        # 3. Per-user rate limit.
        try:
            rate_limiter.check_or_raise(f"mcp:user:{user.id}")
        except AppError as exc:
            await _send_json_error(
                scope,
                receive,
                send,
                status_code=exc.status_code,
                code=exc.code,
                message=exc.message,
                details=exc.details,
                headers=exc.headers,
            )
            return

        # 4. Strict 64 KB body limit (Content-Length check + bounded streaming read).
        max_bytes = settings.mcp_max_body_bytes
        content_length_raw = _get_header(scope, b"content-length")
        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw.strip())
            except ValueError:
                await _send_json_error(
                    scope,
                    receive,
                    send,
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="INVALID_CONTENT_LENGTH",
                    message="Invalid Content-Length header.",
                )
                return
            if content_length < 0:
                await _send_json_error(
                    scope,
                    receive,
                    send,
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="INVALID_CONTENT_LENGTH",
                    message="Invalid Content-Length header.",
                )
                return
            if content_length > max_bytes:
                await _send_json_error(
                    scope,
                    receive,
                    send,
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    code="PAYLOAD_TOO_LARGE",
                    message=f"MCP request body exceeds maximum size of {max_bytes} bytes.",
                    details={"max_bytes": max_bytes},
                )
                return

        effective_receive: Receive = receive
        method = str(scope.get("method", "GET")).upper()
        if method == "POST":
            chunks: list[bytes] = []
            total_read = 0
            while True:
                message = await receive()
                msg_type = message.get("type")
                if msg_type == "http.disconnect":
                    return
                if msg_type != "http.request":
                    continue
                chunk = message.get("body", b"")
                total_read += len(chunk)
                if total_read > max_bytes:
                    await _send_json_error(
                        scope,
                        receive,
                        send,
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        code="PAYLOAD_TOO_LARGE",
                        message=f"MCP request body exceeds maximum size of {max_bytes} bytes.",
                        details={"max_bytes": max_bytes},
                    )
                    return
                if chunk:
                    chunks.append(chunk)
                if not message.get("more_body", False):
                    break

            body_bytes = b"".join(chunks)

            # 5. Reject malformed JSON and non-standard NaN/Infinity tokens cleanly with 400.
            if body_bytes.strip():
                try:
                    json.loads(
                        body_bytes.decode("utf-8"),
                        parse_constant=_reject_non_finite_json_constant,
                    )
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    await _send_json_error(
                        scope,
                        receive,
                        send,
                        status_code=status.HTTP_400_BAD_REQUEST,
                        code="INVALID_JSON",
                        message="Malformed JSON or non-finite numeric constant in MCP request body.",
                    )
                    return

            body_sent = False

            async def _replay_receive() -> Message:
                nonlocal body_sent
                if not body_sent:
                    body_sent = True
                    return {
                        "type": "http.request",
                        "body": body_bytes,
                        "more_body": False,
                    }
                return await receive()

            effective_receive = _replay_receive

        # 6. Optional verified conversation_id header for agent-originated MCP audit linkage.
        verified_conversation_id: uuid.UUID | None = None
        raw_conv_header = _get_header(scope, b"x-twiggy-conversation-id")
        if raw_conv_header:
            try:
                candidate_cid = uuid.UUID(raw_conv_header.strip())
            except ValueError:
                candidate_cid = None
            if candidate_cid is not None:
                async with session_factory() as conv_session:
                    owned_cid = (
                        await conv_session.execute(
                            select(Conversation.id).where(
                                Conversation.id == candidate_cid,
                                Conversation.user_id == user.id,
                            )
                        )
                    ).scalar_one_or_none()
                    verified_conversation_id = owned_cid

        # 7. Bind request-scoped ContextVar and guarantee reset in finally.
        ctx = MCPRequestContext(
            user_id=user.id,
            session_factory=session_factory,
            settings=settings,
            clock=getattr(self._app.state, "clock", None),
            conversation_id=verified_conversation_id,
        )
        ctx_token = set_mcp_context(ctx)
        try:
            await self._session_manager.handle_request(scope, effective_receive, send)
        finally:
            reset_mcp_context(ctx_token)
