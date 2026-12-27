"""
Twiggy Genie Unified FastAPI Application (REST Commerce API + Auth + Eval Token + `/mcp` + Genie SSE).

Django mental-model map:
- Combines Django's `urls.py` + `views.py` in one clean async ASGI router.
- `Depends(get_current_user)` works just like Django's `@login_required` + `request.user`.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.routing import Route

from backend.agent import get_total_llm_spend_usd, stream_genie_turn
from backend.audit import get_recent_audits
from backend.auth import create_access_token, get_current_user, hash_password, verify_password
from backend.commerce import (
    GuardrailRejectionError,
    add_to_cart_service,
    cancel_order_service,
    clear_cart_service,
    get_menu_service,
    get_user_past_preferences,
    list_user_orders_service,
    place_order_service,
    preview_order_service,
    search_restaurants_service,
    track_order_service,
    view_cart_service,
)
from backend.config import BASE_DIR, LLM_API_KEY, LLM_MODEL, LLM_SPEND_CAP_USD
from backend.database import AsyncSessionLocal, get_db, init_db_and_seed
from backend.guardrails import get_city_defaults, normalize_allergens, normalize_city, normalize_diet
from backend.mcp_server import authenticated_mcp_asgi, run_mcp_lifespan
from backend.models import Order, User
from backend.schemas import (
    AddToCartOutput,
    AddToCartRequest,
    AuthResponse,
    CancelOrderOutput,
    CartSummaryOutput,
    ChatRequest,
    EvalTokenRequest,
    EvalTokenResponse,
    GetMenuOutput,
    LoginRequest,
    OrderDetailOutput,
    PlaceOrderOutput,
    PlaceOrderRequest,
    PreviewOrderOutput,
    ProfileUpdateRequest,
    SearchRestaurantsOutput,
    SignupRequest,
    UserProfileOutput,
)


def _serialize_user(user: User) -> UserProfileOutput:
    return UserProfileOutput(
        id=user.id,
        email=user.email,
        name=user.name,
        city=user.city,
        address=user.address,
        lat=user.lat,
        lng=user.lng,
        diet=user.diet,
        allergens=user.allergens,
        budget=user.budget,
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await init_db_and_seed()
    async with run_mcp_lifespan():
        yield


app = FastAPI(
    title="Twiggy Genie Commerce & MCP API",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount `/mcp` (and `/mcp/`) directly as ASGI endpoints so POST /mcp never triggers a 307 redirect
app.router.routes.insert(0, Route("/mcp", endpoint=authenticated_mcp_asgi))
app.router.routes.insert(1, Route("/mcp/", endpoint=authenticated_mcp_asgi))


# --- Health & Config Status ---


@app.get("/api/health")
async def health_check(session: AsyncSession = Depends(get_db)):
    spent = await get_total_llm_spend_usd(session)
    llm_ready = bool(LLM_API_KEY and LLM_API_KEY != "your_muse_spark_api_key_here")
    return {
        "status": "ok",
        "service": "twiggy-genie",
        "mcp_endpoint": "/mcp",
        "llm_configured": llm_ready,
        "llm_model": LLM_MODEL,
        "llm_spend_usd": round(spent, 4),
        "llm_spend_cap_usd": LLM_SPEND_CAP_USD,
    }


@app.get("/api/audits/recent")
async def recent_step_audits(limit: int = Query(default=20, ge=1, le=50)):
    """Developer audit endpoint returning recent step-by-step LLM & MCP traces (kept out of consumer UI)."""
    return {"audits": get_recent_audits(limit=limit)}


# --- Required Automated Test Token Contract (`POST /api/eval/token`) ---


@app.post("/api/eval/token", response_model=EvalTokenResponse)
async def create_eval_token(
    payload: EvalTokenRequest,
    session: AsyncSession = Depends(get_db),
):
    """
    Required contract: create a fresh isolated user matching {diet, allergens, city, budget}
    and return {"token": "..."} usable directly as the `/mcp` Bearer token.
    """
    city = normalize_city(payload.city)
    diet = normalize_diet(payload.diet)
    allergens = normalize_allergens(payload.allergens)
    lat, lng, default_address = get_city_defaults(city)

    rand_tag = secrets.token_hex(6)
    email = f"eval_{rand_tag}@eval.twiggy.in"
    user = User(
        email=email,
        name=f"Eval User ({city})",
        password_hash=hash_password(secrets.token_hex(12)),
        city=city,
        address=default_address,
        lat=lat,
        lng=lng,
        diet=diet,
        allergens_json=json.dumps(allergens),
        budget=payload.budget,
        is_eval_user=True,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)

    token = create_access_token(user.id, user.email)
    return EvalTokenResponse(token=token)


# --- M1: Auth & User Profile ---


@app.post("/api/auth/signup", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def signup(payload: SignupRequest, session: AsyncSession = Depends(get_db)):
    email_clean = payload.email.strip().lower()
    existing = await session.scalar(select(User).where(User.email == email_clean))
    if existing:
        raise HTTPException(status_code=400, detail="An account with this email already exists.")

    city = normalize_city(payload.city)
    def_lat, def_lng, def_addr = get_city_defaults(city)

    user = User(
        email=email_clean,
        name=payload.name.strip(),
        password_hash=hash_password(payload.password),
        city=city,
        address=(payload.address or "").strip() or def_addr,
        lat=payload.lat if payload.lat is not None else def_lat,
        lng=payload.lng if payload.lng is not None else def_lng,
        diet=normalize_diet(payload.diet),
        allergens_json=json.dumps(normalize_allergens(payload.allergens)),
        budget=payload.budget,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)

    return AuthResponse(token=create_access_token(user.id, user.email), user=_serialize_user(user))


@app.post("/api/auth/login", response_model=AuthResponse)
async def login(payload: LoginRequest, session: AsyncSession = Depends(get_db)):
    email_clean = payload.email.strip().lower()
    user = await session.scalar(select(User).where(User.email == email_clean))
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    return AuthResponse(token=create_access_token(user.id, user.email), user=_serialize_user(user))


@app.get("/api/profile", response_model=UserProfileOutput)
async def get_profile(user: User = Depends(get_current_user)):
    return _serialize_user(user)


@app.put("/api/profile", response_model=UserProfileOutput)
async def update_profile(
    payload: ProfileUpdateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    city_changed = False
    if payload.name is not None and payload.name.strip():
        user.name = payload.name.strip()
    if payload.city is not None:
        new_city = normalize_city(payload.city)
        if new_city != user.city:
            user.city = new_city
            city_changed = True
            def_lat, def_lng, def_addr = get_city_defaults(new_city)
            user.lat = def_lat
            user.lng = def_lng
            if payload.address is None:
                user.address = def_addr
    if payload.address is not None and payload.address.strip():
        user.address = payload.address.strip()
    if payload.lat is not None:
        user.lat = payload.lat
    if payload.lng is not None:
        user.lng = payload.lng
    if payload.diet is not None:
        user.diet = normalize_diet(payload.diet)
    if payload.allergens is not None:
        user.allergens = normalize_allergens(payload.allergens)
    if "budget" in payload.model_fields_set:
        user.budget = payload.budget

    if city_changed:
        await clear_cart_service(session, user)

    await session.commit()
    await session.refresh(user)
    return _serialize_user(user)


@app.get("/api/profile/preferences")
async def get_preferences(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    prefs = await get_user_past_preferences(session, user)
    return {"favorites": prefs}


# --- M2: Commerce API (Restaurants, Menus, Carts, Orders & Live Order Stream) ---


@app.get("/api/restaurants", response_model=SearchRestaurantsOutput)
async def search_restaurants_endpoint(
    query: str | None = None,
    city: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    include_closed: bool = True,
    limit: int = Query(default=20, ge=1, le=25),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    return await search_restaurants_service(
        session,
        user,
        query=query,
        city=city,
        cuisine=cuisine,
        veg_only=veg_only,
        max_price=max_price,
        min_rating=min_rating,
        max_eta_minutes=max_eta_minutes,
        min_spice=min_spice,
        max_spice=max_spice,
        include_closed=include_closed,
        limit=limit,
    )


@app.get("/api/restaurants/{restaurant_id}/menu", response_model=GetMenuOutput)
async def get_menu_endpoint(
    restaurant_id: str,
    safe_only: bool = False,
    max_price: int | None = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    try:
        return await get_menu_service(
            session, user, restaurant_id, safe_only=safe_only, max_price=max_price
        )
    except GuardrailRejectionError as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc


@app.get("/api/cart", response_model=CartSummaryOutput)
async def get_cart_endpoint(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    return await view_cart_service(session, user)


@app.post("/api/cart/items", response_model=AddToCartOutput)
async def mutate_cart_endpoint(
    payload: AddToCartRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    res = await add_to_cart_service(
        session,
        user,
        dish_id=payload.dish_id,
        quantity=payload.quantity,
        action=payload.action,
        raise_on_guardrail=False,
    )
    if not res.success:
        raise HTTPException(status_code=400, detail=res.model_dump())
    return res


@app.delete("/api/cart", response_model=CartSummaryOutput)
async def clear_cart_endpoint(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    return await clear_cart_service(session, user)


@app.post("/api/orders/preview", response_model=PreviewOrderOutput)
async def preview_order_endpoint(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    try:
        return await preview_order_service(session, user)
    except GuardrailRejectionError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc


@app.post("/api/orders", response_model=PlaceOrderOutput)
async def place_order_endpoint(
    payload: PlaceOrderRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    try:
        return await place_order_service(
            session,
            user,
            confirmation_id=payload.confirmation_id,
            high_value_confirmed=payload.high_value_confirmed,
        )
    except GuardrailRejectionError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc


@app.get("/api/orders", response_model=list[OrderDetailOutput])
async def list_orders_endpoint(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    return await list_user_orders_service(session, user)


@app.get("/api/orders/{order_id}", response_model=OrderDetailOutput)
async def get_order_endpoint(
    order_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    try:
        return await track_order_service(session, user, order_id=order_id)
    except GuardrailRejectionError as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc


@app.post("/api/orders/{order_id}/cancel", response_model=CancelOrderOutput)
async def cancel_order_endpoint(
    order_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    try:
        return await cancel_order_service(session, user, order_id=order_id)
    except GuardrailRejectionError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc


@app.get("/api/orders/{order_id}/stream")
async def stream_order_status_sse(
    order_id: str,
    token: str | None = Query(default=None, description="Bearer token for browser EventSource"),
    session: AsyncSession = Depends(get_db),
):
    """G3 Live Order Tracking pushed over SSE into the chat."""
    from backend.auth import resolve_user_from_token

    if not token:
        raise HTTPException(status_code=401, detail="Missing token query param for SSE stream.")
    user = await resolve_user_from_token(session, token)
    initial_check = await session.get(Order, order_id)
    if not initial_check or initial_check.user_id != user.id:
        raise HTTPException(status_code=404, detail="Order not found.")

    async def event_gen():
        last_status: str | None = None
        # Stream for up to ~55s per SSE connection (stays well inside Vercel serverless timeout; EventSource auto-reconnects if needed)
        for _ in range(28):
            async with AsyncSessionLocal() as poll_session:
                poll_user = await poll_session.get(User, user.id)
                if not poll_user:
                    break
                detail = await track_order_service(poll_session, poll_user, order_id=order_id)
                if detail.status != last_status:
                    last_status = detail.status
                    yield f"data: {json.dumps(detail.model_dump())}\n\n"
                if detail.status in ("DELIVERED", "CANCELLED"):
                    break
            await asyncio.sleep(2.0)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# --- M4 + G1: Genie Streaming Chat Endpoint ---


@app.post("/api/chat/stream")
async def genie_chat_stream(
    payload: ChatRequest,
    user: User = Depends(get_current_user),
):
    async def sse_generator():
        async with AsyncSessionLocal() as chat_session:
            fresh_user = await chat_session.get(User, user.id)
            if not fresh_user:
                yield f"data: {json.dumps({'type': 'error', 'message': 'User not found'})}\n\n"
                return
            async for event in stream_genie_turn(
                chat_session,
                fresh_user,
                user_message=payload.message,
                history=payload.history,
                high_value_ack_seen=payload.high_value_ack_seen,
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# --- Optional Local Static Frontend Serving (when `frontend/dist` is built) ---

FRONTEND_DIST = BASE_DIR / "frontend" / "dist"
if FRONTEND_DIST.exists():
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        candidate = (FRONTEND_DIST / full_path).resolve()
        if full_path and candidate.is_file() and str(candidate).startswith(str(FRONTEND_DIST.resolve())):
            return FileResponse(str(candidate))
        index_html = FRONTEND_DIST / "index.html"
        if index_html.is_file():
            return FileResponse(str(index_html))
        raise HTTPException(status_code=404, detail="Not found")
