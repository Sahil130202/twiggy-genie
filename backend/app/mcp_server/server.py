"""Official MCP Python SDK server exposing exactly the eight Twiggy Genie tools.

All eight tools delegate directly to the existing Phase 3 domain services
(`catalog_service`, `cart_service`, `order_service`)—zero duplicated business or
safety logic. Every invocation is strictly validated via Pydantic v2
(`extra="forbid"`, `allow_inf_nan=False`), authenticated from the request-scoped
`ContextVar`, serialized with structured error codes on failure, and audited in
an isolated PostgreSQL `tool_audit_logs` session.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
import logging
import time
from typing import Any

from fastapi import status
from mcp.server.lowlevel import Server
import mcp.types as types
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.mcp_server.audit import record_mcp_tool_audit
from app.mcp_server.context import MCPRequestContext, require_mcp_context
from app.mcp_server.schemas import (
    MCPAddToCartInput,
    MCPCancelOrderInput,
    MCPGetMenuInput,
    MCPPlaceOrderInput,
    MCPPreviewOrderInput,
    MCPSearchRestaurantsInput,
    MCPTrackOrderInput,
    MCPViewCartInput,
)
from app.models.user import User
from app.schemas.cart import CartItemAddRequest
from app.schemas.catalog import RestaurantMenuParams, RestaurantSearchParams
from app.schemas.order import (
    OrderCancelRequest,
    OrderPlaceRequest,
    OrderPreviewRequest,
)
from app.services.cart_service import add_cart_item, get_cart
from app.services.catalog_service import get_restaurant_menu, search_restaurants
from app.services.order_service import (
    cancel_order,
    get_order,
    place_order,
    preview_order,
)

logger = logging.getLogger(__name__)

# Authoritative ordered tuple of the exact eight required MCP tool names.
REQUIRED_MCP_TOOL_NAMES: tuple[str, ...] = (
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
)

ToolHandlerFn = Callable[
    [AsyncSession, User, Any, MCPRequestContext],
    Awaitable[BaseModel],
]


@dataclass(frozen=True, slots=True)
class _ToolSpec:
    name: str
    description: str
    input_model: type[BaseModel]
    handler: ToolHandlerFn


async def _handle_search_restaurants(
    session: AsyncSession,
    user: User,
    args: MCPSearchRestaurantsInput,
    ctx: MCPRequestContext,
) -> BaseModel:
    params = RestaurantSearchParams(
        city=args.city,
        cuisine=args.cuisine,
        diet=args.diet,
        max_dish_price=args.max_dish_price,
        min_rating=args.min_rating,
        max_eta_minutes=args.max_eta_minutes,
        min_spice=args.min_spice,
        max_spice=args.max_spice,
        only_open=args.only_open,
        query=args.query,
        delivery_address_id=args.delivery_address_id,
        conversation_id=ctx.conversation_id,
        limit=args.limit,
    )
    return await search_restaurants(session, user, params)


async def _handle_get_menu(
    session: AsyncSession,
    user: User,
    args: MCPGetMenuInput,
    ctx: MCPRequestContext,
) -> BaseModel:
    params = RestaurantMenuParams(
        delivery_address_id=args.delivery_address_id,
        conversation_id=ctx.conversation_id,
        only_safe=args.only_safe,
        query=args.query,
        max_dish_price=args.max_dish_price,
        min_spice=args.min_spice,
        max_spice=args.max_spice,
    )
    return await get_restaurant_menu(session, user, args.restaurant_id, params)


async def _handle_add_to_cart(
    session: AsyncSession,
    user: User,
    args: MCPAddToCartInput,
    ctx: MCPRequestContext,
) -> BaseModel:
    payload = CartItemAddRequest(
        dish_id=args.dish_id,
        quantity=args.quantity,
        max_total_inr=args.max_total_inr,
        replace_cart=args.replace_cart,
        conversation_id=ctx.conversation_id,
    )
    return await add_cart_item(
        session,
        user,
        payload,
        high_value_threshold_inr=ctx.settings.high_value_threshold_inr,
    )


async def _handle_view_cart(
    session: AsyncSession,
    user: User,
    _args: MCPViewCartInput,
    ctx: MCPRequestContext,
) -> BaseModel:
    return await get_cart(
        session,
        user,
        conversation_id=ctx.conversation_id,
        high_value_threshold_inr=ctx.settings.high_value_threshold_inr,
    )


async def _handle_preview_order(
    session: AsyncSession,
    user: User,
    args: MCPPreviewOrderInput,
    ctx: MCPRequestContext,
) -> BaseModel:
    payload = OrderPreviewRequest(
        delivery_address_id=args.delivery_address_id,
        max_total_inr=args.max_total_inr,
        conversation_id=ctx.conversation_id,
    )
    return await preview_order(
        session,
        user,
        payload,
        settings=ctx.settings,
        clock=ctx.clock,
    )


async def _handle_place_order(
    session: AsyncSession,
    user: User,
    args: MCPPlaceOrderInput,
    ctx: MCPRequestContext,
) -> BaseModel:
    payload = OrderPlaceRequest(
        confirmation_id=args.confirmation_id,
        high_value_ack=args.high_value_ack,
        budget_override_ack=args.budget_override_ack,
        conversation_id=ctx.conversation_id,
    )
    return await place_order(
        session,
        user,
        payload,
        settings=ctx.settings,
        clock=ctx.clock,
    )


async def _handle_track_order(
    session: AsyncSession,
    user: User,
    args: MCPTrackOrderInput,
    ctx: MCPRequestContext,
) -> BaseModel:
    return await get_order(
        session,
        user,
        args.order_id,
        settings=ctx.settings,
        clock=ctx.clock,
    )


async def _handle_cancel_order(
    session: AsyncSession,
    user: User,
    args: MCPCancelOrderInput,
    ctx: MCPRequestContext,
) -> BaseModel:
    payload = OrderCancelRequest(reason=args.reason) if args.reason is not None else None
    return await cancel_order(
        session,
        user,
        args.order_id,
        payload,
        settings=ctx.settings,
        clock=ctx.clock,
    )


_TOOL_SPECS: tuple[_ToolSpec, ...] = (
    _ToolSpec(
        name="search_restaurants",
        description=(
            "Search restaurants using city, cuisine, diet, max_dish_price, min_rating, "
            "max_eta_minutes, min_spice/max_spice, only_open, and free-text query. "
            "Always enforces the authenticated user's dietary and allergen profile."
        ),
        input_model=MCPSearchRestaurantsInput,
        handler=_handle_search_restaurants,
    ),
    _ToolSpec(
        name="get_menu",
        description=(
            "Retrieve a restaurant's menu with authoritative prices, availability, ETA, "
            "and per-dish safety assessments for the authenticated user."
        ),
        input_model=MCPGetMenuInput,
        handler=_handle_get_menu,
    ),
    _ToolSpec(
        name="add_to_cart",
        description=(
            "Add or increment a dish in the authenticated user's single-restaurant cart "
            "with backend safety, availability, and optional request-specific max_total_inr enforcement."
        ),
        input_model=MCPAddToCartInput,
        handler=_handle_add_to_cart,
    ),
    _ToolSpec(
        name="view_cart",
        description=(
            "Retrieve the authenticated user's active cart with server-derived totals, "
            "live dish/restaurant availability, and live safety revalidation."
        ),
        input_model=MCPViewCartInput,
        handler=_handle_view_cart,
    ),
    _ToolSpec(
        name="preview_order",
        description=(
            "Validate the authenticated user's cart, calculate server-side totals and ETA, "
            "evaluate request cap / profile budget / high-value thresholds, and issue a "
            "5-minute single-use backend confirmation_id."
        ),
        input_model=MCPPreviewOrderInput,
        handler=_handle_preview_order,
    ),
    _ToolSpec(
        name="place_order",
        description=(
            "Atomically verify a backend-issued confirmation_id, snapshot integrity, live "
            "safety/availability, and required acknowledgments, then place the order."
        ),
        input_model=MCPPlaceOrderInput,
        handler=_handle_place_order,
    ),
    _ToolSpec(
        name="track_order",
        description=(
            "Track an owned order, returning immutable historical item snapshots and "
            "deterministic lifecycle status events."
        ),
        input_model=MCPTrackOrderInput,
        handler=_handle_track_order,
    ),
    _ToolSpec(
        name="cancel_order",
        description=(
            "Cancel an owned order strictly while in PLACED or ACCEPTED status without "
            "restoring items to the active cart."
        ),
        input_model=MCPCancelOrderInput,
        handler=_handle_cancel_order,
    ),
)

_TOOL_REGISTRY: dict[str, _ToolSpec] = {spec.name: spec for spec in _TOOL_SPECS}
assert tuple(_TOOL_REGISTRY.keys()) == REQUIRED_MCP_TOOL_NAMES


def _build_mcp_tool_definitions() -> list[types.Tool]:
    """Build exact MCP Tool descriptors with strict additionalProperties=false schemas."""
    tools: list[types.Tool] = []
    for spec in _TOOL_SPECS:
        schema = spec.input_model.model_json_schema()
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        schema["additionalProperties"] = False
        tools.append(
            types.Tool(
                name=spec.name,
                description=spec.description,
                inputSchema=schema,
            )
        )
    return tools


def _sanitize_pydantic_errors(exc: ValidationError) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for err in exc.errors():
        sanitized.append(
            {
                "loc": [str(part) for part in err.get("loc", ())],
                "msg": str(err.get("msg", "Invalid value")),
                "type": str(err.get("type", "value_error")),
            }
        )
    return sanitized


def _make_error_tool_result(
    *,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> types.CallToolResult:
    """Return a structured MCP CallToolResult with isError=True and zero leaked internals."""
    payload: dict[str, Any] = {
        "error": {
            "code": code,
            "message": message,
            "details": details or {},
        }
    }
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=True))],
        structuredContent=payload,
        isError=True,
    )


def _make_success_tool_result(model: BaseModel) -> types.CallToolResult:
    """Serialize a validated Pydantic domain response into structured MCP content."""
    payload = model.model_dump(mode="json")
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=True))],
        structuredContent=payload,
        isError=False,
    )


def create_mcp_server() -> Server:
    """Create a fresh official MCP SDK Server instance with exactly 8 tools."""
    server = Server("twiggy-genie")
    tool_definitions = _build_mcp_tool_definitions()

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        # Authentication is already verified by MCPSecurityMiddleware, and we
        # defensively confirm a request-scoped identity exists.
        require_mcp_context()
        return tool_definitions

    @server.call_tool(validate_input=False)
    async def call_tool(
        name: str,
        arguments: dict[str, Any] | None,
    ) -> types.CallToolResult:
        started = time.perf_counter()
        raw_args: dict[str, Any] = arguments if isinstance(arguments, dict) else {}
        ctx = require_mcp_context()

        spec = _TOOL_REGISTRY.get(name)
        if spec is None:
            latency_ms = int((time.perf_counter() - started) * 1000)
            await record_mcp_tool_audit(
                session_factory=ctx.session_factory,
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                tool_name=name,
                raw_args=raw_args,
                outcome_code="UNKNOWN_TOOL",
                latency_ms=latency_ms,
            )
            return _make_error_tool_result(
                code="UNKNOWN_TOOL",
                message=f"Unknown MCP tool: {name!r}.",
                details={"allowed_tools": list(REQUIRED_MCP_TOOL_NAMES)},
            )

        if arguments is not None and not isinstance(arguments, dict):
            latency_ms = int((time.perf_counter() - started) * 1000)
            await record_mcp_tool_audit(
                session_factory=ctx.session_factory,
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                tool_name=spec.name,
                raw_args={"_raw_type": type(arguments).__name__},
                outcome_code="VALIDATION_ERROR",
                latency_ms=latency_ms,
            )
            return _make_error_tool_result(
                code="VALIDATION_ERROR",
                message="Tool arguments must be a JSON object.",
            )

        try:
            validated_args = spec.input_model.model_validate(raw_args)
        except ValidationError as exc:
            latency_ms = int((time.perf_counter() - started) * 1000)
            await record_mcp_tool_audit(
                session_factory=ctx.session_factory,
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                tool_name=spec.name,
                raw_args=raw_args,
                outcome_code="VALIDATION_ERROR",
                latency_ms=latency_ms,
            )
            return _make_error_tool_result(
                code="VALIDATION_ERROR",
                message="Tool argument validation failed.",
                details={"errors": _sanitize_pydantic_errors(exc)},
            )

        outcome_code = "OK"
        result: types.CallToolResult
        try:
            async with ctx.session_factory() as session:
                live_user = ctx.user
                if live_user is None:
                    live_user = (
                        await session.execute(
                            select(User).where(User.id == ctx.user_id)
                        )
                    ).scalar_one_or_none()
                    if live_user is None:
                        raise AppError(
                            code="UNAUTHORIZED",
                            message="Invalid or expired authentication token.",
                            status_code=status.HTTP_401_UNAUTHORIZED,
                        )
                domain_response = await spec.handler(
                    session,
                    live_user,
                    validated_args,
                    ctx,
                )
            result = _make_success_tool_result(domain_response)
        except AppError as exc:
            outcome_code = exc.code
            result = _make_error_tool_result(
                code=exc.code,
                message=exc.message,
                details=exc.details,
            )
        except Exception as exc:
            outcome_code = "INTERNAL_SERVER_ERROR"
            logger.exception(
                "Unhandled exception during MCP tool invocation",
                extra={"tool_name": spec.name},
                exc_info=exc,
            )
            result = _make_error_tool_result(
                code="INTERNAL_SERVER_ERROR",
                message="An unexpected internal error occurred while executing the tool.",
            )

        latency_ms = int((time.perf_counter() - started) * 1000)
        await record_mcp_tool_audit(
            session_factory=ctx.session_factory,
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            tool_name=spec.name,
            raw_args=raw_args,
            outcome_code=outcome_code,
            latency_ms=latency_ms,
        )
        return result

    return server
