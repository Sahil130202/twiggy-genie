"""Authenticated MCPToolBridge connecting the Genie agent strictly to `/mcp`.

The agent MUST access all commerce functionality exclusively through the
official MCP Python client SDK (`streamable_http_client` + `ClientSession`)
talking to the existing `/mcp` Streamable HTTP endpoint. It never imports or
calls `CatalogService`, `CartService`, or `OrderService` directly.
"""

from contextlib import AsyncExitStack
from dataclasses import dataclass
import json
import logging
import time
from typing import Any
import uuid

from fastapi import FastAPI, status
import httpx
from httpx import ASGITransport
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.agent.providers.base import ToolDeclaration, redact_secrets
from app.core.errors import AppError

logger = logging.getLogger(__name__)

_INTERNAL_MCP_BASE_URL = "http://twiggy-mcp.internal"
_INTERNAL_MCP_ENDPOINT = f"{_INTERNAL_MCP_BASE_URL}/mcp"
_FORBIDDEN_IDENTITY_KEYS: frozenset[str] = frozenset(
    {"user_id", "authorization", "bearer_token", "access_token", "jwt"}
)


def _extract_http_status_error(exc: BaseException) -> httpx.HTTPStatusError | None:
    """Recursively unwrap ExceptionGroups (AnyIO TaskGroup) to locate HTTPStatusError."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            found = _extract_http_status_error(sub)
            if found is not None:
                return found
    cause = exc.__cause__ or exc.__context__
    if cause is not None and cause is not exc:
        return _extract_http_status_error(cause)
    return None


@dataclass(frozen=True, slots=True)
class MCPToolExecutionResult:
    """Structured result returned from a real MCP `tools/call` invocation."""

    tool_name: str
    is_error: bool
    payload: dict[str, Any]
    raw_text: str
    error_code: str | None
    latency_ms: int


class MCPToolBridge:
    """Authenticated official MCP Streamable HTTP client bound to one user request."""

    def __init__(
        self,
        *,
        fastapi_app: FastAPI | None = None,
        bearer_token: str,
        conversation_id: uuid.UUID | None = None,
        mcp_url: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        if fastapi_app is None and not mcp_url:
            raise ValueError("MCPToolBridge requires either fastapi_app or mcp_url.")
        self._app = fastapi_app
        self._bearer_token = bearer_token
        self._conversation_id = conversation_id
        self._mcp_url = mcp_url or _INTERNAL_MCP_ENDPOINT
        self._timeout_seconds = timeout_seconds
        self._exit_stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self._discovered_tools: list[ToolDeclaration] | None = None

    def __repr__(self) -> str:
        return (
            f"MCPToolBridge(mcp_url={self._mcp_url!r}, "
            f"conversation_id={self._conversation_id!r})"
        )

    async def __aenter__(self) -> "MCPToolBridge":
        stack = AsyncExitStack()
        headers: dict[str, str] = {}
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        if self._conversation_id is not None:
            headers["X-Twiggy-Conversation-Id"] = str(self._conversation_id)

        try:
            if self._app is not None:
                http_client = httpx.AsyncClient(
                    transport=ASGITransport(app=self._app),
                    base_url=_INTERNAL_MCP_BASE_URL,
                    headers=headers,
                    timeout=self._timeout_seconds,
                )
            else:
                http_client = httpx.AsyncClient(
                    headers=headers,
                    timeout=self._timeout_seconds,
                )

            await stack.enter_async_context(http_client)
            read_stream, write_stream, _ = await stack.enter_async_context(
                streamable_http_client(
                    self._mcp_url,
                    http_client=http_client,
                )
            )
            session = await stack.enter_async_context(
                ClientSession(read_stream, write_stream)
            )
            await session.initialize()
            self._exit_stack = stack
            self._session = session
            return self
        except BaseException as exc:
            close_exc: BaseException | None = None
            try:
                await stack.aclose()
            except BaseException as teardown_err:
                close_exc = teardown_err
            status_err = _extract_http_status_error(exc) or (
                _extract_http_status_error(close_exc) if close_exc is not None else None
            )
            if status_err is not None and status_err.response.status_code == status.HTTP_401_UNAUTHORIZED:
                raise AppError(
                    code="UNAUTHORIZED",
                    message="MCP server rejected authentication token.",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    headers={"WWW-Authenticate": "Bearer"},
                ) from None
            if status_err is not None and status_err.response.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
                raise AppError(
                    code="RATE_LIMIT_EXCEEDED",
                    message="MCP server rate limit exceeded.",
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                ) from None
            safe_msg = redact_secrets(
                f"Failed to connect to MCP server: {type(exc).__name__}",
                secrets=(self._bearer_token,),
            )
            logger.warning("MCPToolBridge initialization failed: %s", safe_msg)
            raise AppError(
                code="MCP_CONNECTION_ERROR",
                message="Failed to initialize MCP commerce session.",
                status_code=status.HTTP_502_BAD_GATEWAY,
            ) from None

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._session = None
        if self._exit_stack is not None:
            await self._exit_stack.aclose()
            self._exit_stack = None

    def _require_session(self) -> ClientSession:
        if self._session is None:
            raise RuntimeError("MCPToolBridge must be used inside an `async with` block.")
        return self._session

    async def discover_tools(self, *, force_refresh: bool = False) -> list[ToolDeclaration]:
        """Discover authoritative commerce tool schemas via MCP `tools/list`."""
        if self._discovered_tools is not None and not force_refresh:
            return list(self._discovered_tools)

        session = self._require_session()
        try:
            listed = await session.list_tools()
        except BaseException as exc:
            status_err = _extract_http_status_error(exc)
            if status_err is not None and status_err.response.status_code == status.HTTP_401_UNAUTHORIZED:
                raise AppError(
                    code="UNAUTHORIZED",
                    message="MCP server rejected authentication token.",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    headers={"WWW-Authenticate": "Bearer"},
                ) from None
            raise AppError(
                code="MCP_DISCOVERY_ERROR",
                message="Failed to discover tools from MCP server.",
                status_code=status.HTTP_502_BAD_GATEWAY,
            ) from None

        declarations: list[ToolDeclaration] = []
        for tool in listed.tools:
            schema = (
                dict(tool.inputSchema)
                if isinstance(tool.inputSchema, dict)
                else {"type": "object", "properties": {}, "additionalProperties": False}
            )
            declarations.append(
                ToolDeclaration(
                    name=tool.name,
                    description=tool.description or "",
                    input_schema=schema,
                )
            )
        self._discovered_tools = declarations
        return list(declarations)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> MCPToolExecutionResult:
        """Invoke a commerce tool strictly over `/mcp` via MCP `tools/call`."""
        session = self._require_session()
        started = time.perf_counter()
        args = dict(arguments) if isinstance(arguments, dict) else {}

        # Belt-and-suspenders guard: never allow identity/token injection in args.
        forbidden_present = sorted(
            key for key in args if str(key).lower() in _FORBIDDEN_IDENTITY_KEYS
        )
        if forbidden_present:
            latency_ms = int((time.perf_counter() - started) * 1000)
            error_payload = {
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Tool arguments must not contain identity or credential fields.",
                    "details": {"forbidden_fields": forbidden_present},
                }
            }
            return MCPToolExecutionResult(
                tool_name=name,
                is_error=True,
                payload=error_payload,
                raw_text=json.dumps(error_payload, ensure_ascii=True),
                error_code="VALIDATION_ERROR",
                latency_ms=latency_ms,
            )

        try:
            mcp_result = await session.call_tool(name, args)
        except BaseException as exc:
            status_err = _extract_http_status_error(exc)
            if status_err is not None and status_err.response.status_code == status.HTTP_401_UNAUTHORIZED:
                raise AppError(
                    code="UNAUTHORIZED",
                    message="MCP server rejected authentication token.",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    headers={"WWW-Authenticate": "Bearer"},
                ) from None
            latency_ms = int((time.perf_counter() - started) * 1000)
            error_payload = {
                "error": {
                    "code": "MCP_CALL_FAILED",
                    "message": redact_secrets(
                        f"MCP tool invocation failed: {type(exc).__name__}",
                        secrets=(self._bearer_token,),
                    ),
                    "details": {},
                }
            }
            return MCPToolExecutionResult(
                tool_name=name,
                is_error=True,
                payload=error_payload,
                raw_text=json.dumps(error_payload, ensure_ascii=True),
                error_code="MCP_CALL_FAILED",
                latency_ms=latency_ms,
            )

        latency_ms = int((time.perf_counter() - started) * 1000)
        is_error = bool(mcp_result.isError)
        text_parts: list[str] = []
        for item in mcp_result.content or []:
            text_val = getattr(item, "text", None)
            if isinstance(text_val, str):
                text_parts.append(text_val)
        raw_text = "\n".join(text_parts).strip()

        payload: dict[str, Any]
        if isinstance(mcp_result.structuredContent, dict):
            payload = dict(mcp_result.structuredContent)
        else:
            try:
                parsed = json.loads(raw_text) if raw_text else {}
                payload = parsed if isinstance(parsed, dict) else {"value": parsed}
            except json.JSONDecodeError:
                payload = {"raw_text": raw_text}

        error_code: str | None = None
        if is_error:
            err_obj = payload.get("error")
            if isinstance(err_obj, dict) and isinstance(err_obj.get("code"), str):
                error_code = err_obj["code"]
            else:
                error_code = "MCP_TOOL_ERROR"

        if not raw_text:
            raw_text = json.dumps(payload, ensure_ascii=True)

        return MCPToolExecutionResult(
            tool_name=name,
            is_error=is_error,
            payload=payload,
            raw_text=raw_text,
            error_code=error_code,
            latency_ms=latency_ms,
        )
