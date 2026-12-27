"""
Typed Request/Response & MCP Tool Schemas.

Django mental-model map:
- Equivalent to Django REST Framework `Serializer` classes.
- Used identically by FastAPI REST endpoints AND MCP tool `inputSchema`/`outputSchema`.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

DietType = Literal["veg", "jain", "eggetarian", "nonveg"]


# --- Auth & Profile Schemas (M1 + /api/eval/token) ---


class SignupRequest(BaseModel):
    email: str = Field(..., description="User email address")
    password: str = Field(..., min_length=6, description="Account password (min 6 chars)")
    name: str = Field(..., min_length=1, description="Full name")
    city: str = Field(default="Bengaluru", description="One of Bengaluru, Mumbai, Delhi, Hyderabad, Pune, Chennai")
    address: str | None = Field(default=None, description="Street delivery address")
    lat: float | None = Field(default=None, description="Delivery latitude")
    lng: float | None = Field(default=None, description="Delivery longitude")
    diet: str = Field(default="veg", description="veg | jain | eggetarian | nonveg")
    allergens: list[str] = Field(default_factory=list, description="List of allergens, e.g. ['peanut', 'dairy']")
    budget: int | None = Field(default=500, ge=50, description="Default per-order budget in INR")


class LoginRequest(BaseModel):
    email: str
    password: str


class ProfileUpdateRequest(BaseModel):
    name: str | None = None
    city: str | None = None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    diet: str | None = None
    allergens: list[str] | None = None
    budget: int | None = Field(default=None, ge=50)


class EvalTokenRequest(BaseModel):
    diet: str = Field(default="veg", description="veg | jain | eggetarian | nonveg")
    allergens: list[str] = Field(default_factory=list, description="Allergens list")
    city: str = Field(default="Bengaluru", description="Delivery city")
    budget: int | None = Field(default=None, description="Optional default budget in INR")


class EvalTokenResponse(BaseModel):
    token: str


class UserProfileOutput(BaseModel):
    id: str
    email: str
    name: str
    city: str
    address: str
    lat: float
    lng: float
    diet: str
    allergens: list[str]
    budget: int | None


class AuthResponse(BaseModel):
    token: str
    user: UserProfileOutput


# --- Commerce & MCP Tool Output Schemas (M2 + M3 + M5) ---


class MatchedDishSummary(BaseModel):
    id: str
    restaurant_id: str
    restaurant_name: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int = Field(..., ge=0, le=5)
    allergens: list[str]
    price: int
    prep_minutes: int
    eta_minutes: int
    rating: float


class RestaurantSearchResultItem(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    description: str
    rating: float
    open_hours: str
    is_open: bool
    price_band: int
    distance_km: float
    travel_minutes: int
    estimated_eta_minutes: int
    safe_dish_count: int
    matching_safe_dishes: list[MatchedDishSummary] = Field(default_factory=list)
    injection_sanitized: bool = False


class SearchRestaurantsOutput(BaseModel):
    city: str
    user_diet: str
    user_allergens: list[str]
    user_budget: int | None
    query: str | None = None
    exact_dish_match_found: bool = True
    total_open_matches: int
    blocked_by_safety_count: int = 0
    blocked_by_safety_summary: str | None = None
    safe_alternatives: list[MatchedDishSummary] = Field(default_factory=list)
    restaurants: list[RestaurantSearchResultItem]


class MenuDishItem(BaseModel):
    id: str
    restaurant_id: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int = Field(..., ge=0, le=5)
    allergens: list[str]
    price: int
    prep_minutes: int
    eta_minutes: int
    rating: float
    is_safe_for_user: bool
    blocked_reasons: list[str] = Field(default_factory=list)


class GetMenuOutput(BaseModel):
    restaurant_id: str
    restaurant_name: str
    city: str
    cuisine: str
    description: str
    is_open: bool
    open_hours: str
    rating: float
    price_band: int
    distance_km: float
    travel_minutes: int
    injection_sanitized: bool = False
    safe_dish_count: int
    total_dish_count: int
    dishes: list[MenuDishItem]


class CartLineItem(BaseModel):
    dish_id: str
    name: str
    restaurant_id: str
    restaurant_name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int = Field(..., ge=0, le=5)
    allergens: list[str]
    unit_price: int
    quantity: int
    line_total: int
    prep_minutes: int


class CartSummaryOutput(BaseModel):
    restaurant_id: str | None = None
    restaurant_name: str | None = None
    city: str
    is_restaurant_open: bool = True
    items: list[CartLineItem] = Field(default_factory=list)
    item_count: int = 0
    total_amount: int = 0
    delivery_fee: int = 0
    distance_km: float = 0.0
    prep_minutes: int = 0
    travel_minutes: int = 0
    eta_minutes: int = 0
    user_budget: int | None = None
    exceeds_profile_budget: bool = False
    budget_warning: str | None = None
    exceeds_2000_threshold: bool = False
    high_value_warning: str | None = None


class AddToCartRequest(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=0, le=50)
    action: Literal["add", "set", "remove"] = "add"


class AddToCartOutput(BaseModel):
    success: bool
    status: str
    message: str
    guardrail_triggered: str | None = None
    safe_alternatives: list[MatchedDishSummary] = Field(default_factory=list)
    suggested_pairings: list[MatchedDishSummary] = Field(
        default_factory=list,
        description="Grounded accompaniment dishes (bread/rice/noodles/side) from the SAME restaurant safe for this user",
    )
    switched_from_restaurant: str | None = None
    cart: CartSummaryOutput


class PreviewOrderOutput(BaseModel):
    success: bool
    message: str
    confirmation_id: str
    expires_at: str
    requires_user_confirmation: bool = True
    requires_high_value_reconfirmation: bool = False
    high_value_prompt: str | None = None
    delivery_address: str
    cart: CartSummaryOutput


class PlaceOrderRequest(BaseModel):
    confirmation_id: str
    high_value_confirmed: bool = False


class OrderLineItemOutput(BaseModel):
    dish_id: str
    name: str
    unit_price: int
    quantity: int
    line_total: int
    veg_type: str
    jain_friendly: bool = False
    spice_level: int = 0
    allergens: list[str] = Field(default_factory=list)


class OrderTimelineStep(BaseModel):
    status: str
    label: str
    reached: bool


class OrderDetailOutput(BaseModel):
    order_id: str
    user_id: str
    restaurant_id: str
    restaurant_name: str
    status: str
    items: list[OrderLineItemOutput]
    total_amount: int
    delivery_address: str
    city: str
    eta_minutes: int
    remaining_minutes: int
    confirmation_id: str
    placed_at: str
    cancelled_at: str | None = None
    can_cancel: bool
    timeline: list[OrderTimelineStep]


class PlaceOrderOutput(BaseModel):
    success: bool
    status: str
    message: str
    requires_high_value_reconfirmation: bool = False
    order: OrderDetailOutput


class CancelOrderOutput(BaseModel):
    success: bool
    message: str
    order: OrderDetailOutput


# --- Chat Schemas (M4 + G1) ---


class ChatHistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    history: list[ChatHistoryMessage] = Field(default_factory=list)
    high_value_ack_seen: bool = Field(
        default=False,
        description="True when the assistant already asked the second >₹2,000 confirmation prompt",
    )
