"""Request-scoped authenticated MCP context backed by contextvars.ContextVar.

Never stores process-global mutable user state. Each concurrent MCP request
binds its own verified identity token before dispatch and resets it reliably
in a `finally` block.
"""

from contextvars import ContextVar, Token
from dataclasses import dataclass
import uuid

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.errors import AppError
from app.models.user import User
from app.services.lifecycle_service import ClockFn


@dataclass(frozen=True, slots=True)
class MCPRequestContext:
    """Immutable per-request identity and runtime dependencies for MCP tools."""

    user_id: uuid.UUID
    session_factory: async_sessionmaker[AsyncSession]
    settings: Settings
    user: User | None = None
    clock: ClockFn | None = None
    conversation_id: uuid.UUID | None = None


_mcp_context_var: ContextVar[MCPRequestContext | None] = ContextVar(
    "twiggy_mcp_request_context",
    default=None,
)


def set_mcp_context(context: MCPRequestContext) -> Token[MCPRequestContext | None]:
    """Bind authenticated context for the current async execution flow."""
    return _mcp_context_var.set(context)


def reset_mcp_context(token: Token[MCPRequestContext | None]) -> None:
    """Restore previous ContextVar state after request completion."""
    _mcp_context_var.reset(token)


def require_mcp_context() -> MCPRequestContext:
    """Retrieve the active request-scoped MCP context or fail closed with 401."""
    ctx = _mcp_context_var.get()
    if ctx is None:
        raise AppError(
            code="UNAUTHORIZED",
            message="Missing authenticated MCP request context.",
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": "Bearer"},
        )
    return ctx
