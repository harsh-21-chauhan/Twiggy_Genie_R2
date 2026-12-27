"""
Twiggy Remote Streamable HTTP MCP Server (`/mcp`) — M3 + M5.

Exposes the exact 8 required MCP tools with typed Pydantic input & output schemas,
authenticated per user via `Authorization: Bearer <token>`, in stateless Streamable HTTP
mode so it runs reliably both locally and on Vercel Serverless.
"""

from __future__ import annotations

import contextvars
import json
import time
from contextlib import asynccontextmanager
from typing import Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.audit import record_mcp_tool_audit
from backend.auth import decode_access_token, extract_bearer_token
from backend.commerce import (
    GuardrailRejectionError,
    add_to_cart_service,
    cancel_order_service,
    get_menu_service,
    place_order_service,
    preview_order_service,
    search_restaurants_service,
    track_order_service,
    view_cart_service,
)
from backend.database import AsyncSessionLocal, init_db_and_seed
from backend.models import User
from backend.schemas import (
    AddToCartOutput,
    CancelOrderOutput,
    CartSummaryOutput,
    GetMenuOutput,
    OrderDetailOutput,
    PlaceOrderOutput,
    PreviewOrderOutput,
    SearchRestaurantsOutput,
)

_current_mcp_user_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_mcp_user_id", default=None
)

mcp_server = MCPServer(
    name="twiggy-genie-mcp",
    title="Twiggy Food Delivery MCP Server",
    version="1.0.0",
    instructions=(
        "Twiggy Food Delivery MCP tools. All tools run under the authenticated user's profile "
        "(city, delivery address, diet, allergens, default budget). "
        "Safety guardrails are enforced in code: allergen/diet violations and closed restaurants are blocked. "
        "Always call preview_order and get explicit user confirmation before calling place_order; "
        "if total_amount > ₹2,000, ask the user a second explicit high-value confirmation and pass high_value_confirmed=True."
    ),
)


async def _get_authenticated_user(session) -> User:
    uid = _current_mcp_user_id.get()
    if not uid:
        raise ToolError("UNAUTHORIZED: Missing authenticated user context for MCP call.")
    user = await session.get(User, uid)
    if not user:
        raise ToolError("UNAUTHORIZED: User associated with bearer token does not exist.")
    return user


@mcp_server.tool(
    name="search_restaurants",
    description=(
        "Search open Twiggy restaurants and matching safe dishes in the user's city. "
        "Supports filtering by dish/cuisine/restaurant query, cuisine, veg_only, max_price (INR), "
        "min_rating, max_eta_minutes (prep + distance travel time), and spice level (0-5). "
        "Automatically filters matching_safe_dishes against the user's diet and allergens and reports blocked dishes."
    ),
    structured_output=True,
)
async def search_restaurants(
    query: str | None = Field(
        default=None,
        description="Dish name, cuisine, spice/mood preference, or restaurant name/number (e.g. 'chicken biryani', 'spicy', 'dessert')",
    ),
    cuisine: str | None = Field(
        default=None,
        description="Optional exact cuisine filter: South Indian, North Indian, Chinese, Biryani, Street Food, Healthy, Desserts, Seafood",
    ),
    veg_only: bool = Field(default=False, description="If true, restrict dishes strictly to vegetarian options"),
    max_price: int | None = Field(default=None, ge=1, description="Maximum dish price in INR"),
    min_rating: float | None = Field(default=None, ge=0.0, le=5.0, description="Minimum restaurant rating (0-5)"),
    max_eta_minutes: int | None = Field(default=None, ge=5, description="Maximum total delivery ETA in minutes"),
    min_spice: int | None = Field(default=None, ge=0, le=5, description="Minimum spice level (0 to 5)"),
    max_spice: int | None = Field(default=None, ge=0, le=5, description="Maximum spice level (0 to 5)"),
    include_closed: bool = Field(default=False, description="Include closed restaurants (closed restaurants cannot take orders)"),
) -> SearchRestaurantsOutput:
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        user = await _get_authenticated_user(session)
        return await search_restaurants_service(
            session,
            user,
            query=query,
            cuisine=cuisine,
            veg_only=veg_only,
            max_price=max_price,
            min_rating=min_rating,
            max_eta_minutes=max_eta_minutes,
            min_spice=min_spice,
            max_spice=max_spice,
            include_closed=include_closed,
        )


@mcp_server.tool(
    name="get_menu",
    description=(
        "Fetch the full menu of a restaurant by restaurant_id (e.g. 'R001'). "
        "Each dish includes price, veg_type, jain_friendly, spice_level (0-5), allergens, "
        "eta_minutes (prep + distance travel), and deterministic safety flags (is_safe_for_user, blocked_reasons)."
    ),
    structured_output=True,
)
async def get_menu(
    restaurant_id: str = Field(..., description="Restaurant ID such as 'R001'"),
    safe_only: bool = Field(default=False, description="If true, return only dishes safe for the user's diet and allergens"),
    max_price: int | None = Field(default=None, ge=1, description="Optional maximum dish price in INR"),
) -> GetMenuOutput:
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        user = await _get_authenticated_user(session)
        try:
            return await get_menu_service(
                session, user, restaurant_id, safe_only=safe_only, max_price=max_price
            )
        except GuardrailRejectionError as exc:
            raise ToolError(exc.message) from exc


@mcp_server.tool(
    name="add_to_cart",
    description=(
        "Add, update, or remove a dish in the authenticated user's cart by dish_id (e.g. 'D0001'). "
        "Code guardrails deterministically block closed restaurants, cross-city restaurants, "
        "user allergens, and diet violations. Supports action='add' (default), 'set' (set exact quantity), or 'remove' (or quantity=0)."
    ),
    structured_output=True,
)
async def add_to_cart(
    dish_id: str = Field(..., description="Dish ID such as 'D0001'"),
    quantity: int = Field(default=1, ge=0, le=50, description="Quantity to add or set (0 removes the dish)"),
    action: Literal["add", "set", "remove"] = Field(
        default="add",
        description="'add' increments quantity, 'set' sets exact quantity, 'remove' deletes the item from cart",
    ),
) -> AddToCartOutput:
    await init_db_and_seed()
    t0 = time.perf_counter()
    async with AsyncSessionLocal() as session:
        user = await _get_authenticated_user(session)
        try:
            res = await add_to_cart_service(
                session,
                user,
                dish_id=dish_id,
                quantity=quantity,
                action=action,
                raise_on_guardrail=True,
            )
            record_mcp_tool_audit(
                user_email=user.email,
                city=user.city,
                diet=user.diet,
                allergens=user.allergens,
                tool_name="add_to_cart",
                args={"dish_id": dish_id, "quantity": quantity, "action": action},
                ok=True,
                duration_ms=(time.perf_counter() - t0) * 1000,
                detail=res.message,
            )
            return res
        except GuardrailRejectionError as exc:
            record_mcp_tool_audit(
                user_email=user.email,
                city=user.city,
                diet=user.diet,
                allergens=user.allergens,
                tool_name="add_to_cart",
                args={"dish_id": dish_id, "quantity": quantity, "action": action},
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000,
                detail=exc.message,
            )
            raise ToolError(exc.message) from exc


@mcp_server.tool(
    name="view_cart",
    description=(
        "View the authenticated user's current cart items, total_amount (INR), "
        "delivery ETA (prep + distance travel time), and any budget or >₹2,000 high-value warnings."
    ),
    structured_output=True,
)
async def view_cart() -> CartSummaryOutput:
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        user = await _get_authenticated_user(session)
        return await view_cart_service(session, user)


@mcp_server.tool(
    name="preview_order",
    description=(
        "Validate the current cart against all safety and open-restaurant rules and generate a "
        "short-lived, single-use confirmation_id required by place_order. "
        "Always show this preview to the user and wait for explicit confirmation before calling place_order."
    ),
    structured_output=True,
)
async def preview_order() -> PreviewOrderOutput:
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        user = await _get_authenticated_user(session)
        try:
            return await preview_order_service(session, user)
        except GuardrailRejectionError as exc:
            raise ToolError(exc.message) from exc


@mcp_server.tool(
    name="place_order",
    description=(
        "Place an order for the current cart using a valid, unexpired confirmation_id from preview_order. "
        "Fails if confirmation_id is missing, invalid, expired, already used, or if cart changed since preview_order. "
        "If order total exceeds ₹2,000, you MUST ask the user a second explicit confirmation and set high_value_confirmed=True."
    ),
    structured_output=True,
)
async def place_order(
    confirmation_id: str = Field(..., description="Valid confirmation_id returned by preview_order"),
    high_value_confirmed: bool = Field(
        default=False,
        description="Set True ONLY after asking the user a second explicit confirmation when total_amount > ₹2,000",
    ),
) -> PlaceOrderOutput:
    await init_db_and_seed()
    t0 = time.perf_counter()
    async with AsyncSessionLocal() as session:
        user = await _get_authenticated_user(session)
        try:
            res = await place_order_service(
                session,
                user,
                confirmation_id=confirmation_id,
                high_value_confirmed=high_value_confirmed,
            )
            record_mcp_tool_audit(
                user_email=user.email,
                city=user.city,
                diet=user.diet,
                allergens=user.allergens,
                tool_name="place_order",
                args={"confirmation_id": confirmation_id, "high_value_confirmed": high_value_confirmed},
                ok=True,
                duration_ms=(time.perf_counter() - t0) * 1000,
                detail=res.message,
            )
            return res
        except GuardrailRejectionError as exc:
            record_mcp_tool_audit(
                user_email=user.email,
                city=user.city,
                diet=user.diet,
                allergens=user.allergens,
                tool_name="place_order",
                args={"confirmation_id": confirmation_id, "high_value_confirmed": high_value_confirmed},
                ok=False,
                duration_ms=(time.perf_counter() - t0) * 1000,
                detail=exc.message,
            )
            raise ToolError(exc.message) from exc


@mcp_server.tool(
    name="track_order",
    description=(
        "Track an order's live lifecycle status (PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED) "
        "and remaining ETA. Defaults to the user's most recent order if order_id is omitted."
    ),
    structured_output=True,
)
async def track_order(
    order_id: str | None = Field(default=None, description="Optional Order ID (e.g. 'ORD-1A2B3C4D'); defaults to latest order"),
) -> OrderDetailOutput:
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        user = await _get_authenticated_user(session)
        try:
            return await track_order_service(session, user, order_id=order_id)
        except GuardrailRejectionError as exc:
            raise ToolError(exc.message) from exc


@mcp_server.tool(
    name="cancel_order",
    description=(
        "Cancel an existing order belonging to the authenticated user. "
        "Allowed while order status is PLACED, ACCEPTED, or PREPARING; rejected once OUT_FOR_DELIVERY or DELIVERED."
    ),
    structured_output=True,
)
async def cancel_order(
    order_id: str = Field(..., description="Order ID to cancel (e.g. 'ORD-1A2B3C4D')"),
) -> CancelOrderOutput:
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        user = await _get_authenticated_user(session)
        try:
            return await cancel_order_service(session, user, order_id=order_id)
        except GuardrailRejectionError as exc:
            raise ToolError(exc.message) from exc


def _build_inner_mcp_starlette():
    return mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


# Build the inner stateless Streamable HTTP Starlette app (disabling localhost-only DNS rebinding check for cloud deployment)
_inner_mcp_starlette = _build_inner_mcp_starlette()


class AuthenticatedMCPASGIApp:
    """ASGI gate enforcing per-user JWT Bearer auth + browser CORS for MCP Inspector on `/mcp`."""

    CORS_HEADERS: list[tuple[bytes, bytes]] = [
        (b"access-control-allow-origin", b"*"),
        (b"access-control-allow-methods", b"GET, POST, DELETE, OPTIONS"),
        (
            b"access-control-allow-headers",
            b"Authorization, Content-Type, Accept, MCP-Session-Id, Mcp-Session-Id, mcp-protocol-version, Last-Event-ID",
        ),
        (b"access-control-expose-headers", b"MCP-Session-Id, Mcp-Session-Id"),
    ]

    def __init__(self, inner: ASGIApp) -> None:
        self.inner = inner

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        if method == "OPTIONS":
            await self._send_raw(send, 204, b"", extra_headers=self.CORS_HEADERS)
            return

        headers_dict = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        auth_header = headers_dict.get("authorization")
        accept_header = headers_dict.get("accept", "")

        # When a human opens `/mcp` directly in a browser address bar (GET + Accept: text/html, no Bearer token),
        # show a friendly MCP endpoint info page instead of raw JSON 401; all POST / programmatic MCP calls still get strict 401.
        if method == "GET" and not auth_header and "text/html" in accept_header.lower():
            html = (
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<title>Twiggy MCP Server · Streamable HTTP</title>"
                "<style>body{font-family:system-ui,-apple-system,sans-serif;max-width:680px;margin:3rem auto;padding:0 1.25rem;color:#1c1c1c;line-height:1.55}"
                ".pill{display:inline-block;background:#eefbf3;color:#24963f;font-weight:700;padding:.25rem .7rem;border-radius:999px;font-size:.82rem}"
                "pre{background:#18181b;color:#f4f4f5;padding:1rem;border-radius:10px;overflow-x:auto;font-size:.82rem}"
                "code{background:#f3f4f6;padding:.15rem .4rem;border-radius:4px;font-size:.88em}</style></head><body>"
                "<span class='pill'>● MCP Streamable HTTP Ready</span>"
                "<h1 style='margin:.6rem 0 .3rem'>Twiggy Genie MCP Endpoint (<code>/mcp</code>)</h1>"
                "<p>This URL is a <strong>Model Context Protocol (Streamable HTTP)</strong> endpoint for AI clients "
                "(Claude Desktop, Cursor, MCP Inspector), not a regular browser webpage. Direct browser visits have no "
                "<code>Authorization: Bearer &lt;token&gt;</code> header, while authenticated MCP clients connect over JSON-RPC POST.</p>"
                "<h3>1. Mint a Test Bearer Token</h3>"
                "<pre>curl -X POST http://127.0.0.1:8000/api/eval/token \\\n"
                "  -H 'Content-Type: application/json' \\\n"
                "  -d '{\"diet\":\"veg\",\"allergens\":[\"peanut\"],\"city\":\"Bengaluru\",\"budget\":500}'</pre>"
                "<h3>2. Connect Any MCP Client</h3>"
                "<pre>{\n  \"mcpServers\": {\n    \"twiggy-genie\": {\n      \"url\": \"http://127.0.0.1:8000/mcp\",\n"
                "      \"headers\": { \"Authorization\": \"Bearer &lt;YOUR_TOKEN&gt;\" }\n    }\n  }\n}</pre>"
                "<p style='font-size:.88rem;color:#696969'>Active tools: <code>search_restaurants</code>, <code>get_menu</code>, "
                "<code>add_to_cart</code>, <code>view_cart</code>, <code>preview_order</code>, <code>place_order</code>, "
                "<code>track_order</code>, <code>cancel_order</code>.</p></body></html>"
            ).encode("utf-8")
            await self._send_raw(
                send,
                200,
                html,
                extra_headers=[*self.CORS_HEADERS, (b"content-type", b"text/html; charset=utf-8")],
            )
            return

        try:
            token = extract_bearer_token(auth_header)
            user_id = decode_access_token(token)
        except Exception as exc:
            detail = getattr(exc, "detail", str(exc))
            body = json.dumps({"error": "unauthorized", "detail": detail}).encode("utf-8")
            await self._send_raw(
                send,
                401,
                body,
                extra_headers=[
                    *self.CORS_HEADERS,
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                ],
            )
            return

        # Normalize `/mcp/` to `/mcp` so both trailing and non-trailing slash work without 307 redirects
        patched_scope = dict(scope)
        if patched_scope.get("path") == "/mcp/":
            patched_scope["path"] = "/mcp"

        async def send_with_cors(message):
            if message["type"] == "http.response.start":
                existing = list(message.get("headers", []))
                existing_keys = {k.lower() for k, _ in existing}
                for hk, hv in self.CORS_HEADERS:
                    if hk.lower() not in existing_keys:
                        existing.append((hk, hv))
                message = {**message, "headers": existing}
            await send(message)

        ctx_token = _current_mcp_user_id.set(user_id)
        try:
            sm = mcp_server.session_manager
            if getattr(sm, "_task_group", None) is None:
                # Serverless ASGI hosts (like Vercel) invoke HTTP requests without entering FastAPI lifespan;
                # spin up a fresh stateless StreamableHTTP session manager per request automatically.
                fresh_inner = _build_inner_mcp_starlette()
                fresh_sm = mcp_server.session_manager
                async with fresh_sm.run():
                    await fresh_inner(patched_scope, receive, send_with_cors)
            else:
                await self.inner(patched_scope, receive, send_with_cors)
        finally:
            _current_mcp_user_id.reset(ctx_token)

    @staticmethod
    async def _send_raw(
        send: Send,
        status_code: int,
        body: bytes,
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        headers = list(extra_headers or [])
        headers.append((b"content-length", str(len(body)).encode("ascii")))
        await send({"type": "http.response.start", "status": status_code, "headers": headers})
        await send({"type": "http.response.body", "body": body})


authenticated_mcp_asgi = AuthenticatedMCPASGIApp(_inner_mcp_starlette)


@asynccontextmanager
async def run_mcp_lifespan():
    """
    Re-entrant lifespan manager for MCP StreamableHTTPSessionManager.
    Prevents RuntimeError across multiple pytest tests OR warm Vercel serverless lifespan cycles.
    """
    global _inner_mcp_starlette
    sm = mcp_server.session_manager
    if getattr(sm, "_has_started", False):
        _inner_mcp_starlette = _build_inner_mcp_starlette()
        authenticated_mcp_asgi.inner = _inner_mcp_starlette
        sm = mcp_server.session_manager
    async with sm.run():
        yield
