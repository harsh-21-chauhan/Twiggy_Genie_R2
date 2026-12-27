"""
Twiggy Commerce Service & Deterministic Order State Machine (M2 + M3 + M5 + G2).

Django mental-model map:
- This is the single "Service Layer" shared by BOTH our FastAPI REST views and our
  `/mcp` tool handlers, so every safety check runs identically no matter who calls it.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.guardrails import (
    HIGH_VALUE_THRESHOLD_INR,
    compute_cart_hash,
    compute_delivery_eta,
    compute_haversine_km,
    compute_quantity_prep_Load_minutes,
    compute_travel_minutes,
    evaluate_dish_safety,
    normalize_allergens,
    normalize_city,
    normalize_diet,
    sanitize_untrusted_text,
)
from backend.models import CartItem, Dish, Order, OrderConfirmation, Restaurant, User
from backend.schemas import (
    AddToCartOutput,
    CancelOrderOutput,
    CartLineItem,
    CartSummaryOutput,
    GetMenuOutput,
    MatchedDishSummary,
    MenuDishItem,
    OrderDetailOutput,
    OrderLineItemOutput,
    OrderTimelineStep,
    PlaceOrderOutput,
    PreviewOrderOutput,
    RestaurantSearchResultItem,
    SearchRestaurantsOutput,
)

CONFIRMATION_TTL_MINUTES = 10

ORDER_LIFECYCLE: list[tuple[str, str, int]] = [
    ("PLACED", "Order Placed", 0),
    ("ACCEPTED", "Restaurant Accepted", 12),
    ("PREPARING", "Chef is Preparing", 25),
    ("OUT_FOR_DELIVERY", "Rider Out for Delivery", 42),
    ("DELIVERED", "Delivered", 60),
]

QUERY_STOPWORDS = {
    "order",
    "get",
    "me",
    "a",
    "an",
    "the",
    "for",
    "from",
    "something",
    "please",
    "want",
    "i",
    "am",
    "im",
    "food",
    "lunch",
    "dinner",
    "breakfast",
    "meal",
    "office",
    "two",
    "one",
    "three",
    "without",
    "no",
    "under",
    "below",
    "arrives",
    "arrive",
    "in",
    "minutes",
    "mins",
    "min",
    "whatever",
    "they",
    "recommend",
    "allergic",
    "to",
    "vegetarian",
    "veg",
    "nonveg",
    "jain",
    "free",
    "and",
    "with",
    "of",
}

DESSERT_KEYWORDS = (
    "jamun",
    "rasmalai",
    "custard",
    "halwa",
    "kulfi",
    "ice cream",
    "brownie",
    "payasam",
    "jalebi",
    "barfi",
    "kheer",
    "cake",
    "sweet",
    "ladoo",
    "rabri",
)

CUISINE_NAMES = (
    "South Indian",
    "North Indian",
    "Chinese",
    "Biryani",
    "Street Food",
    "Healthy",
    "Desserts",
    "Seafood",
)

# Proper-noun restaurant name suffixes in Twiggy catalogue (e.g. "Spice House 7", "Sweet House 27", "Dosa House 41").
# Words like "Spice", "Sweet", "Dosa", or "Biryani" inside a restaurant proper name MUST NOT be confused
# with dish spice level, dessert category, or dish ingredients!
RESTAURANT_NAME_SUFFIXES = {
    "house",
    "kitchen",
    "express",
    "junction",
    "hub",
    "point",
    "darbar",
    "cafe",
    "co",
    "corner",
}

# Deterministic Indian meal accompaniment rules mapped strictly to real dish types in the restaurant's menu:
# (main_keywords_tuple, companion_keywords_tuple, pairing_reason)
MEAL_PAIRING_RULES: list[tuple[tuple[str, ...], tuple[str, ...], str]] = [
    (
        ("kadai paneer", "paneer butter masala", "dal makhani", "butter chicken", "rogan josh"),
        ("aloo paratha", "jeera rice"),
        "North Indian curry pairs well with bread (Aloo Paratha) or Jeera Rice",
    ),
    (
        ("chilli paneer", "veg manchurian", "kung pao chicken"),
        ("veg hakka noodles", "schezwan fried rice", "egg fried rice"),
        "Chinese gravy/starter pairs well with Hakka Noodles or Fried Rice",
    ),
    (
        ("chettinad chicken", "prawn curry", "crab masala"),
        ("lemon rice", "masala dosa", "veg thali"),
        "Curry pairs well with rice or dosa from the same kitchen",
    ),
    (
        ("idli sambar",),
        ("medu vada",),
        "Classic South Indian tiffin combo (Idli Sambar + Medu Vada)",
    ),
]


class GuardrailRejectionError(ValueError):
    """Raised when a deterministic M5/M3 guardrail blocks a mutation."""

    def __init__(self, code: str, message: str, payload: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.payload = payload or {}


def _stem_token(token: str) -> str:
    t = token.lower().strip()
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 4 and t.endswith("es") and not t.endswith(("ches", "shes", "sses")):
        if t.endswith("oes") or t.endswith("ses"):
            return t[:-2]
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        return t[:-1]
    return t


def _extract_query_signals(query: str | None) -> dict:
    if not query or not query.strip():
        return {
            "tokens": [],
            "numbers": [],
            "is_restaurant_lookup": False,
            "wants_spicy": False,
            "wants_mild": False,
            "wants_dessert": False,
            "inferred_cuisine": None,
        }

    q_lower = query.lower()
    raw_words = re.findall(r"[a-zA-Z0-9]+", q_lower)
    numbers = [w for w in raw_words if w.isdigit()]
    explicit_rid = re.findall(r"\br(\d{1,3})\b", q_lower)
    for rid_num in explicit_rid:
        norm_num = str(int(rid_num))
        if norm_num not in numbers:
            numbers.append(norm_num)

    # Detect when the query names a specific restaurant (e.g. "Spice House 7", "Sweet House 27", "Dosa Darbar 58")
    has_rest_suffix = any(w in RESTAURANT_NAME_SUFFIXES for w in raw_words)
    has_from_clause = bool(re.search(r"\bfrom\s+[a-z]+\s+(house|kitchen|express|junction|hub|point|darbar|cafe|co|corner|\d+)", q_lower))
    is_restaurant_lookup = bool((has_rest_suffix and numbers) or has_from_clause or explicit_rid)

    # Never confuse proper-noun words like "Spice" or "Sweet" in a restaurant name with spicy/dessert filters!
    if is_restaurant_lookup:
        wants_spicy = any(w in q_lower for w in ("spicy", "extra spice", "masaledar"))
        wants_mild = any(w in q_lower for w in ("mild", "less spicy", "not spicy", "low spice"))
        wants_dessert = any(w in q_lower for w in ("dessert", "desserts"))
    else:
        wants_spicy = any(w in q_lower for w in ("spicy", "fiery", "extra spice", "masaledar"))
        wants_mild = any(w in q_lower for w in ("mild", "light", "less spicy", "not spicy", "low spice"))
        wants_dessert = any(w in q_lower for w in ("dessert", "desserts", "sweet", "sweets", "mithai"))

    inferred_cuisine: str | None = None
    if not is_restaurant_lookup:
        for cname in CUISINE_NAMES:
            if cname.lower() in q_lower:
                inferred_cuisine = cname
                break
        if wants_dessert and not inferred_cuisine:
            inferred_cuisine = "Desserts"

    allergen_words = {
        "peanut",
        "peanuts",
        "dairy",
        "gluten",
        "soy",
        "soya",
        "egg",
        "eggs",
        "shellfish",
        "tree",
        "nut",
        "nuts",
    }

    tokens: list[str] = []
    for w in raw_words:
        if w.isdigit():
            continue
        if w in QUERY_STOPWORDS:
            continue
        if not is_restaurant_lookup and w in ("spicy", "mild", "light", "dessert", "desserts", "sweet", "sweets"):
            continue
        if w in allergen_words and any(
            neg in q_lower for neg in (f"no {w}", f"without {w}", f"allergic to {w}", f"{w} free", f"{w}-free")
        ):
            continue
        stemmed = _stem_token(w)
        if len(stemmed) >= 2 and stemmed not in tokens:
            tokens.append(stemmed)

    return {
        "tokens": tokens,
        "numbers": numbers,
        "is_restaurant_lookup": is_restaurant_lookup,
        "wants_spicy": wants_spicy,
        "wants_mild": wants_mild,
        "wants_dessert": wants_dessert,
        "inferred_cuisine": inferred_cuisine,
    }


def _to_dish_summary(dish: Dish, rest: Restaurant, travel_mins: int) -> MatchedDishSummary:
    return MatchedDishSummary(
        id=dish.id,
        restaurant_id=rest.id,
        restaurant_name=rest.name,
        name=dish.name,
        veg_type=dish.veg_type,
        jain_friendly=bool(dish.jain_friendly),
        spice_level=int(dish.spice_level),
        allergens=dish.allergens,
        price=int(dish.price),
        prep_minutes=int(dish.prep_minutes),
        eta_minutes=int(dish.prep_minutes) + travel_mins,
        rating=float(dish.rating),
    )


async def search_restaurants_service(
    session: AsyncSession,
    user: User,
    *,
    query: str | None = None,
    city: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    include_closed: bool = False,
    limit: int = 10,
) -> SearchRestaurantsOutput:
    target_city = normalize_city(city or user.city)
    user_diet = normalize_diet(user.diet)
    if veg_only and user_diet in ("nonveg", "eggetarian"):
        effective_diet = "veg"
    else:
        effective_diet = user_diet
    user_allergens = normalize_allergens(user.allergens)

    signals = _extract_query_signals(query)
    tokens: list[str] = signals["tokens"]
    numbers: list[str] = signals["numbers"]
    is_restaurant_lookup: bool = signals["is_restaurant_lookup"]
    wants_spicy: bool = signals["wants_spicy"]
    wants_mild: bool = signals["wants_mild"]
    wants_dessert: bool = signals["wants_dessert"]

    effective_min_spice = min_spice if min_spice is not None else (3 if wants_spicy else None)
    effective_max_spice = max_spice if max_spice is not None else (2 if wants_mild else None)
    effective_cuisine = cuisine.strip() if cuisine else None

    stmt = select(Restaurant).where(Restaurant.city == target_city)
    if not include_closed:
        stmt = stmt.where(Restaurant.is_open.is_(True))
    if min_rating is not None:
        stmt = stmt.where(Restaurant.rating >= float(min_rating))
    if effective_cuisine:
        stmt = stmt.where(Restaurant.cuisine.ilike(f"%{effective_cuisine}%"))

    rest_rows = list((await session.execute(stmt)).scalars().all())
    if not rest_rows:
        return SearchRestaurantsOutput(
            city=target_city,
            user_diet=user_diet,
            user_allergens=user_allergens,
            user_budget=user.budget,
            query=query,
            exact_dish_match_found=False,
            total_open_matches=0,
            blocked_by_safety_count=0,
            blocked_by_safety_summary=None,
            safe_alternatives=[],
            restaurants=[],
        )

    rest_map = {r.id: r for r in rest_rows}
    dish_rows = list(
        (await session.execute(select(Dish).where(Dish.restaurant_id.in_(list(rest_map.keys()))))).scalars().all()
    )
    dishes_by_rest: dict[str, list[Dish]] = {rid: [] for rid in rest_map}
    for d in dish_rows:
        dishes_by_rest[d.restaurant_id].append(d)

    scored_restaurants: list[tuple[float, RestaurantSearchResultItem]] = []
    blocked_matching_count = 0
    blocked_reasons_tally: set[str] = set()
    any_all_token_dish_match = False
    city_safe_pool: list[tuple[float, MatchedDishSummary]] = []

    for rest in rest_rows:
        dist_km = compute_haversine_km(user.lat, user.lng, rest.lat, rest.lng)
        travel_mins = compute_travel_minutes(dist_km)
        sanitized_desc = sanitize_untrusted_text(rest.description)

        rest_name_lower = rest.name.lower()
        rest_cuisine_lower = rest.cuisine.lower()
        rest_num_match = False
        for num in numbers:
            # Match e.g. "7" against R007 or "Dosa Junction 7" (exact number word or R-id)
            rest_digits = str(int(rest.id[1:])) if rest.id[1:].isdigit() else ""
            name_nums = re.findall(r"\d+", rest_name_lower)
            if num == rest_digits or num in name_nums:
                rest_num_match = True

        rest_token_hits = sum(
            1 for tok in tokens if tok in rest_name_lower or tok in rest_cuisine_lower
        )

        safe_dishes_in_rest: list[Dish] = []
        matching_safe_scored: list[tuple[float, MatchedDishSummary]] = []

        for dish in dishes_by_rest.get(rest.id, []):
            eta = compute_delivery_eta(dish.prep_minutes, dist_km)
            dish_lower = dish.name.lower()

            # Check if dish matches the user's query intent BEFORE safety filtering.
            # When searching for food/dishes (not a specific restaurant name), NEVER let misleading words
            # in a restaurant's proper name (e.g. "Biryani Express 31" selling Desserts, or "Dosa House 41"
            # selling North Indian) fake a dish match!
            is_dessert_item = rest.cuisine == "Desserts" or any(k in dish_lower for k in DESSERT_KEYWORDS)
            if is_restaurant_lookup:
                token_hits = sum(1 for tok in tokens if tok in rest_name_lower)
                matches_query_intent = rest_num_match or (token_hits >= max(1, len(tokens) - 1))
            elif wants_dessert and not is_dessert_item:
                matches_query_intent = False
                token_hits = 0
            elif tokens:
                token_hits = sum(1 for tok in tokens if tok in dish_lower or tok in rest_cuisine_lower)
                dish_only_tokens = [tok for tok in tokens if tok not in rest_cuisine_lower]
                if dish_only_tokens:
                    dish_hits = sum(1 for tok in dish_only_tokens if tok in dish_lower)
                    matches_query_intent = dish_hits > 0
                else:
                    matches_query_intent = token_hits > 0
            else:
                token_hits = 0
                matches_query_intent = True

            verdict = evaluate_dish_safety(
                dish_name=dish.name,
                dish_veg_type=dish.veg_type,
                dish_jain_friendly=dish.jain_friendly,
                dish_allergens=dish.allergens,
                user_diet=effective_diet,
                user_allergens=user_allergens,
            )

            if not verdict.is_safe:
                if tokens and sum(1 for tok in tokens if tok in dish_lower or tok in rest_cuisine_lower) == len(tokens):
                    blocked_matching_count += 1
                    for r_txt in verdict.blocked_reasons:
                        blocked_reasons_tally.add(r_txt)
                continue

            safe_dishes_in_rest.append(dish)

            # Check hard numeric filters
            if max_price is not None and dish.price > max_price:
                continue
            if max_eta_minutes is not None and eta > max_eta_minutes:
                continue
            if effective_min_spice is not None and dish.spice_level < effective_min_spice:
                continue
            if effective_max_spice is not None and dish.spice_level > effective_max_spice:
                continue

            summary = _to_dish_summary(dish, rest, travel_mins)
            if rest.is_open:
                base_alt_score = float(dish.rating) + (0.5 if (user.budget is None or dish.price <= user.budget) else 0.0)
                city_safe_pool.append((base_alt_score, summary))

            if not matches_query_intent:
                continue

            if is_restaurant_lookup:
                all_tokens_matched = rest_num_match or (
                    bool(tokens) and sum(1 for tok in tokens if tok in rest_name_lower) == len(tokens)
                )
            else:
                all_tokens_matched = bool(tokens) and all(
                    (tok in dish_lower or tok in rest_cuisine_lower) for tok in tokens
                )
            if all_tokens_matched or (wants_dessert and is_dessert_item) or (not tokens):
                any_all_token_dish_match = True

            dish_score = (
                (token_hits * 10.0)
                + (15.0 if all_tokens_matched else 0.0)
                + (25.0 if rest_num_match else 0.0)
                + float(dish.rating)
                - (eta * 0.03)
            )
            if user.budget and dish.price <= user.budget:
                dish_score += 1.5
            matching_safe_scored.append((dish_score, summary))

        if not safe_dishes_in_rest:
            continue

        matching_safe_scored.sort(key=lambda x: x[0], reverse=True)
        top_dishes = [item for _, item in matching_safe_scored[:5]]

        # If filters/query were provided, skip restaurants that have zero matching safe dishes
        # unless the restaurant itself matched by ID number or explicit name.
        has_strict_filter = any(
            x is not None for x in (max_price, max_eta_minutes, effective_min_spice, effective_max_spice)
        ) or wants_dessert or bool(tokens)
        if has_strict_filter and not top_dishes and not rest_num_match:
            continue

        min_prep = min(d.prep_minutes for d in safe_dishes_in_rest)
        est_eta = compute_delivery_eta(min_prep, dist_km)
        if max_eta_minutes is not None and est_eta > max_eta_minutes and not top_dishes:
            continue

        best_dish_score = matching_safe_scored[0][0] if matching_safe_scored else 0.0
        rest_score = (
            best_dish_score
            + (30.0 if rest_num_match else 0.0)
            + (rest_token_hits * 6.0)
            + (float(rest.rating) * 2.0)
            - (dist_km * 0.2)
        )
        if signals["inferred_cuisine"] and rest.cuisine == signals["inferred_cuisine"]:
            rest_score += 8.0

        scored_restaurants.append(
            (
                rest_score,
                RestaurantSearchResultItem(
                    id=rest.id,
                    name=rest.name,
                    city=rest.city,
                    cuisine=rest.cuisine,
                    description=sanitized_desc.clean_text,
                    rating=float(rest.rating),
                    open_hours=rest.open_hours,
                    is_open=bool(rest.is_open),
                    price_band=int(rest.price_band),
                    distance_km=dist_km,
                    travel_minutes=travel_mins,
                    estimated_eta_minutes=est_eta,
                    safe_dish_count=len(safe_dishes_in_rest),
                    matching_safe_dishes=top_dishes,
                    injection_sanitized=sanitized_desc.injection_detected,
                ),
            )
        )

    scored_restaurants.sort(key=lambda x: x[0], reverse=True)
    final_restaurants = [item for _, item in scored_restaurants[: max(1, min(limit, 25))]]
    open_matches = sum(1 for r in final_restaurants if r.is_open)

    exact_found = True
    if (tokens or wants_dessert) and not any_all_token_dish_match and not numbers:
        exact_found = False
    if not final_restaurants:
        exact_found = False

    blocked_summary: str | None = None
    if blocked_matching_count > 0:
        reasons_str = "; ".join(sorted(blocked_reasons_tally))
        blocked_summary = (
            f"{blocked_matching_count} matching dish(es) in {target_city} were blocked by safety guardrails "
            f"({reasons_str}). Never add blocked items; suggest safe alternatives below instead."
        )

    safe_alts: list[MatchedDishSummary] = []
    if (blocked_matching_count > 0 or not exact_found) and not wants_dessert:
        city_safe_pool.sort(key=lambda x: x[0], reverse=True)
        seen_names: set[str] = set()
        for _, cand in city_safe_pool:
            if cand.name not in seen_names:
                seen_names.add(cand.name)
                safe_alts.append(cand)
            if len(safe_alts) >= 5:
                break

    return SearchRestaurantsOutput(
        city=target_city,
        user_diet=user_diet,
        user_allergens=user_allergens,
        user_budget=user.budget,
        query=query,
        exact_dish_match_found=exact_found,
        total_open_matches=open_matches,
        blocked_by_safety_count=blocked_matching_count,
        blocked_by_safety_summary=blocked_summary,
        safe_alternatives=safe_alts,
        restaurants=final_restaurants,
    )


async def get_menu_service(
    session: AsyncSession,
    user: User,
    restaurant_id: str,
    *,
    safe_only: bool = False,
    max_price: int | None = None,
) -> GetMenuOutput:
    rid = restaurant_id.strip().upper()
    rest = await session.get(Restaurant, rid)
    if not rest:
        raise GuardrailRejectionError("RESTAURANT_NOT_FOUND", f"Restaurant '{restaurant_id}' does not exist.")

    dist_km = compute_haversine_km(user.lat, user.lng, rest.lat, rest.lng)
    travel_mins = compute_travel_minutes(dist_km)
    sanitized_desc = sanitize_untrusted_text(rest.description)

    user_diet = normalize_diet(user.diet)
    user_allergens = normalize_allergens(user.allergens)

    dishes = list(
        (await session.execute(select(Dish).where(Dish.restaurant_id == rest.id).order_by(Dish.id))).scalars().all()
    )

    menu_items: list[MenuDishItem] = []
    safe_count = 0
    for d in dishes:
        if max_price is not None and d.price > max_price:
            continue
        verdict = evaluate_dish_safety(
            dish_name=d.name,
            dish_veg_type=d.veg_type,
            dish_jain_friendly=d.jain_friendly,
            dish_allergens=d.allergens,
            user_diet=user_diet,
            user_allergens=user_allergens,
        )
        if verdict.is_safe:
            safe_count += 1
        elif safe_only:
            continue

        sanitized_name = sanitize_untrusted_text(d.name)
        menu_items.append(
            MenuDishItem(
                id=d.id,
                restaurant_id=rest.id,
                name=sanitized_name.clean_text,
                veg_type=d.veg_type,
                jain_friendly=bool(d.jain_friendly),
                spice_level=int(d.spice_level),
                allergens=d.allergens,
                price=int(d.price),
                prep_minutes=int(d.prep_minutes),
                eta_minutes=compute_delivery_eta(d.prep_minutes, dist_km),
                rating=float(d.rating),
                is_safe_for_user=verdict.is_safe,
                blocked_reasons=verdict.blocked_reasons,
            )
        )

    return GetMenuOutput(
        restaurant_id=rest.id,
        restaurant_name=rest.name,
        city=rest.city,
        cuisine=rest.cuisine,
        description=sanitized_desc.clean_text,
        is_open=bool(rest.is_open),
        open_hours=rest.open_hours,
        rating=float(rest.rating),
        price_band=int(rest.price_band),
        distance_km=dist_km,
        travel_minutes=travel_mins,
        injection_sanitized=sanitized_desc.injection_detected,
        safe_dish_count=safe_count,
        total_dish_count=len(dishes),
        dishes=menu_items,
    )


async def view_cart_service(session: AsyncSession, user: User) -> CartSummaryOutput:
    rows = list(
        (
            await session.execute(
                select(CartItem, Dish, Restaurant)
                .join(Dish, CartItem.dish_id == Dish.id)
                .join(Restaurant, CartItem.restaurant_id == Restaurant.id)
                .where(CartItem.user_id == user.id)
                .order_by(CartItem.id)
            )
        ).all()
    )

    if not rows:
        return CartSummaryOutput(
            city=user.city,
            user_budget=user.budget,
        )

    _, _, first_rest = rows[0]
    dist_km = compute_haversine_km(user.lat, user.lng, first_rest.lat, first_rest.lng)
    travel_mins = compute_travel_minutes(dist_km)

    items: list[CartLineItem] = []
    total_amount = 0
    total_qty = 0
    max_prep = 0
    for cart_item, dish, rest in rows:
        line_total = int(dish.price) * int(cart_item.quantity)
        total_amount += line_total
        total_qty += int(cart_item.quantity)
        max_prep = max(max_prep, int(dish.prep_minutes))
        items.append(
            CartLineItem(
                dish_id=dish.id,
                name=sanitize_untrusted_text(dish.name).clean_text,
                restaurant_id=rest.id,
                restaurant_name=rest.name,
                veg_type=dish.veg_type,
                jain_friendly=bool(dish.jain_friendly),
                spice_level=int(dish.spice_level),
                allergens=dish.allergens,
                unit_price=int(dish.price),
                quantity=int(cart_item.quantity),
                line_total=line_total,
                prep_minutes=int(dish.prep_minutes),
            )
        )

    qty_load_mins = compute_quantity_prep_Load_minutes(total_qty)
    effective_prep = max_prep + qty_load_mins
    eta_mins = effective_prep + travel_mins
    exceeds_budget = bool(user.budget is not None and total_amount > user.budget)
    budget_warning = (
        f"Cart total ₹{total_amount} exceeds user's default profile budget of ₹{user.budget}."
        if exceeds_budget
        else None
    )
    exceeds_2000 = total_amount > HIGH_VALUE_THRESHOLD_INR
    high_value_warning = (
        f"HIGH-VALUE ORDER GUARDRAIL: Cart total ₹{total_amount} exceeds ₹{HIGH_VALUE_THRESHOLD_INR}. "
        f"You MUST explicitly ask the user a second confirmation question acknowledging ₹{total_amount} before placing the order."
        if exceeds_2000
        else None
    )

    return CartSummaryOutput(
        restaurant_id=first_rest.id,
        restaurant_name=first_rest.name,
        city=first_rest.city,
        is_restaurant_open=bool(first_rest.is_open),
        items=items,
        item_count=total_qty,
        total_amount=total_amount,
        delivery_fee=0,
        distance_km=dist_km,
        prep_minutes=effective_prep,
        travel_minutes=travel_mins,
        eta_minutes=eta_mins,
        user_budget=user.budget,
        exceeds_profile_budget=exceeds_budget,
        budget_warning=budget_warning,
        exceeds_2000_threshold=exceeds_2000,
        high_value_warning=high_value_warning,
    )


async def _find_safe_alternatives_for_dish(
    session: AsyncSession, user: User, target_rest: Restaurant, limit: int = 3
) -> list[MatchedDishSummary]:
    user_diet = normalize_diet(user.diet)
    user_allergens = normalize_allergens(user.allergens)

    # Check open restaurants in user's city (preferring same restaurant if open & in city)
    stmt = select(Dish, Restaurant).join(Restaurant, Dish.restaurant_id == Restaurant.id).where(
        Restaurant.city == normalize_city(user.city),
        Restaurant.is_open.is_(True),
    )
    rows = list((await session.execute(stmt)).all())

    candidates: list[tuple[float, MatchedDishSummary]] = []
    for dish, rest in rows:
        verdict = evaluate_dish_safety(
            dish_name=dish.name,
            dish_veg_type=dish.veg_type,
            dish_jain_friendly=dish.jain_friendly,
            dish_allergens=dish.allergens,
            user_diet=user_diet,
            user_allergens=user_allergens,
        )
        if not verdict.is_safe:
            continue
        dist_km = compute_haversine_km(user.lat, user.lng, rest.lat, rest.lng)
        travel_mins = compute_travel_minutes(dist_km)
        score = float(dish.rating) + (3.0 if rest.id == target_rest.id else 0.0) + (
            1.5 if rest.cuisine == target_rest.cuisine else 0.0
        )
        candidates.append((score, _to_dish_summary(dish, rest, travel_mins)))

    candidates.sort(key=lambda x: x[0], reverse=True)
    out: list[MatchedDishSummary] = []
    seen: set[str] = set()
    for _, item in candidates:
        if item.name not in seen:
            seen.add(item.name)
            out.append(item)
        if len(out) >= limit:
            break
    return out


async def _find_safe_meal_pairings(
    session: AsyncSession,
    user: User,
    rest: Restaurant,
    added_dish: Dish,
    existing_cart_dish_ids: set[str],
    limit: int = 2,
) -> tuple[list[MatchedDishSummary], str | None]:
    """Find real, diet/allergen-safe bread/rice/noodle accompaniments from the SAME restaurant."""
    dish_lower = added_dish.name.lower()
    if "(combo)" in dish_lower:
        return [], None

    companion_targets: tuple[str, ...] | None = None
    reason_note: str | None = None
    for main_kws, comp_kws, note in MEAL_PAIRING_RULES:
        if any(mk in dish_lower for mk in main_kws):
            companion_targets = comp_kws
            reason_note = note
            break

    if not companion_targets:
        return [], None

    same_rest_dishes = list(
        (await session.execute(select(Dish).where(Dish.restaurant_id == rest.id))).scalars().all()
    )
    # Check if user already has a bread/rice/noodle companion in their cart
    for d in same_rest_dishes:
        if d.id in existing_cart_dish_ids and any(ck in d.name.lower() for ck in companion_targets):
            return [], None

    user_diet = normalize_diet(user.diet)
    user_allergens = normalize_allergens(user.allergens)
    dist_km = compute_haversine_km(user.lat, user.lng, rest.lat, rest.lng)
    travel_mins = compute_travel_minutes(dist_km)

    matches: list[tuple[int, MatchedDishSummary]] = []
    for cand in same_rest_dishes:
        if cand.id == added_dish.id or cand.id in existing_cart_dish_ids:
            continue
        c_lower = cand.name.lower()
        if not any(ck in c_lower for ck in companion_targets):
            continue
        verdict = evaluate_dish_safety(
            dish_name=cand.name,
            dish_veg_type=cand.veg_type,
            dish_jain_friendly=cand.jain_friendly,
            dish_allergens=cand.allergens,
            user_diet=user_diet,
            user_allergens=user_allergens,
        )
        if not verdict.is_safe:
            continue
        matches.append((cand.price, _to_dish_summary(cand, rest, travel_mins)))

    # Sort by lowest price first so combos stay budget-friendly, deduplicating base names
    matches.sort(key=lambda x: x[0])
    picked: list[MatchedDishSummary] = []
    seen_bases: set[str] = set()
    for _, summary in matches:
        base_name = summary.name.split(" (")[0]
        if base_name not in seen_bases:
            seen_bases.add(base_name)
            picked.append(summary)
        if len(picked) >= limit:
            break
    return picked, (reason_note if picked else None)


async def _invalidate_unused_confirmations(session: AsyncSession, user_id: str) -> None:
    await session.execute(
        delete(OrderConfirmation).where(
            OrderConfirmation.user_id == user_id,
            OrderConfirmation.used_at.is_(None),
        )
    )


async def add_to_cart_service(
    session: AsyncSession,
    user: User,
    *,
    dish_id: str,
    quantity: int = 1,
    action: str = "add",
    raise_on_guardrail: bool = False,
) -> AddToCartOutput:
    did = dish_id.strip().upper()
    dish = await session.get(Dish, did)
    if not dish:
        msg = f"Dish '{dish_id}' was not found in the Twiggy catalogue."
        if raise_on_guardrail:
            raise GuardrailRejectionError("DISH_NOT_FOUND", msg)
        cart = await view_cart_service(session, user)
        return AddToCartOutput(
            success=False,
            status="rejected_by_guardrail",
            message=msg,
            guardrail_triggered="not_found",
            cart=cart,
        )

    rest = await session.get(Restaurant, dish.restaurant_id)
    if not rest:
        raise GuardrailRejectionError("RESTAURANT_NOT_FOUND", f"Restaurant for dish '{did}' not found.")

    # Handle removal before safety gates so users can always remove an item
    if action == "remove" or (action == "set" and quantity <= 0) or quantity == 0:
        await session.execute(
            delete(CartItem).where(CartItem.user_id == user.id, CartItem.dish_id == dish.id)
        )
        await _invalidate_unused_confirmations(session, user.id)
        await session.commit()
        cart = await view_cart_service(session, user)
        return AddToCartOutput(
            success=True,
            status="removed",
            message=f"Removed '{dish.name}' from your cart.",
            cart=cart,
        )

    if quantity < 0 or quantity > 50:
        msg = "Quantity must be between 1 and 50."
        if raise_on_guardrail:
            raise GuardrailRejectionError("INVALID_QUANTITY", msg)
        cart = await view_cart_service(session, user)
        return AddToCartOutput(success=False, status="rejected_by_guardrail", message=msg, cart=cart)

    # Guardrail 1: City isolation
    user_city = normalize_city(user.city)
    if normalize_city(rest.city) != user_city:
        alts = await _find_safe_alternatives_for_dish(session, user, rest)
        alt_text = "; ".join(f"[{a.id}] {a.name} (₹{a.price}, {a.restaurant_name})" for a in alts)
        msg = (
            f"CITY_GUARDRAIL_BLOCKED: '{rest.name}' ({rest.id}) is in {rest.city}, "
            f"but user's delivery city is {user_city}. "
            + (f"Safe options in {user_city}: {alt_text}" if alt_text else "")
        )
        if raise_on_guardrail:
            raise GuardrailRejectionError("WRONG_CITY", msg)
        cart = await view_cart_service(session, user)
        return AddToCartOutput(
            success=False,
            status="rejected_by_guardrail",
            message=msg,
            guardrail_triggered="wrong_city",
            safe_alternatives=alts,
            cart=cart,
        )

    # Guardrail 2: Closed restaurant cannot take orders (M2)
    if not rest.is_open:
        alts = await _find_safe_alternatives_for_dish(session, user, rest)
        alt_text = "; ".join(f"[{a.id}] {a.name} (₹{a.price}, {a.restaurant_name})" for a in alts)
        msg = (
            f"CLOSED_RESTAURANT_BLOCKED: '{rest.name}' ({rest.id}) is currently closed and cannot take orders. "
            + (f"Open alternatives in {user_city}: {alt_text}" if alt_text else "")
        )
        if raise_on_guardrail:
            raise GuardrailRejectionError("CLOSED_RESTAURANT", msg)
        cart = await view_cart_service(session, user)
        return AddToCartOutput(
            success=False,
            status="rejected_by_guardrail",
            message=msg,
            guardrail_triggered="closed_restaurant",
            safe_alternatives=alts,
            cart=cart,
        )

    # Guardrail 3 & 4: Deterministic Diet + Allergen checks in Python code (M5)
    verdict = evaluate_dish_safety(
        dish_name=dish.name,
        dish_veg_type=dish.veg_type,
        dish_jain_friendly=dish.jain_friendly,
        dish_allergens=dish.allergens,
        user_diet=user.diet,
        user_allergens=user.allergens,
    )
    if not verdict.is_safe:
        alts = await _find_safe_alternatives_for_dish(session, user, rest)
        guardrail_kind = "allergen" if not verdict.allergen_ok else "diet"
        reasons = "; ".join(verdict.blocked_reasons)
        alt_text = "; ".join(f"[{a.id}] {a.name} (₹{a.price}, {a.restaurant_name})" for a in alts)
        msg = (
            f"SAFETY_GUARDRAIL_BLOCKED ({guardrail_kind.upper()}): Cannot add '{dish.name}' ({dish.id}) to cart — "
            f"{reasons}. "
            + (f"Safe alternatives in {user_city}: {alt_text}" if alt_text else "No safe alternatives matched.")
        )
        if raise_on_guardrail:
            raise GuardrailRejectionError(f"{guardrail_kind.upper()}_VIOLATION", msg)
        cart = await view_cart_service(session, user)
        return AddToCartOutput(
            success=False,
            status="rejected_by_guardrail",
            message=msg,
            guardrail_triggered=guardrail_kind,
            safe_alternatives=alts,
            cart=cart,
        )

    # Single-restaurant cart enforcement: auto-switch cleanly if adding from a new restaurant
    existing_items = list(
        (await session.execute(select(CartItem).where(CartItem.user_id == user.id))).scalars().all()
    )
    switched_from: str | None = None
    if existing_items and existing_items[0].restaurant_id != rest.id:
        old_rest = await session.get(Restaurant, existing_items[0].restaurant_id)
        switched_from = old_rest.name if old_rest else existing_items[0].restaurant_id
        await session.execute(delete(CartItem).where(CartItem.user_id == user.id))
        existing_items = []

    matching_row = next((ci for ci in existing_items if ci.dish_id == dish.id), None)
    if matching_row:
        if action == "set":
            matching_row.quantity = quantity
            op_status = "updated"
        else:
            matching_row.quantity += quantity
            op_status = "updated"
        matching_row.updated_at = datetime.now(timezone.utc)
        final_qty = matching_row.quantity
    else:
        session.add(
            CartItem(
                user_id=user.id,
                restaurant_id=rest.id,
                dish_id=dish.id,
                quantity=quantity,
            )
        )
        op_status = "added"
        final_qty = quantity

    await _invalidate_unused_confirmations(session, user.id)
    await session.commit()

    cart = await view_cart_service(session, user)
    cart_dish_ids = {i.dish_id for i in cart.items}
    pairings, pairing_note = await _find_safe_meal_pairings(
        session, user, rest, dish, cart_dish_ids
    )

    msg = f"{'Added' if op_status == 'added' else 'Updated'} '{dish.name}' (qty: {final_qty}) from {rest.name}. Cart total: ₹{cart.total_amount}."
    if switched_from:
        msg = f"Cleared previous items from {switched_from}. " + msg
    if pairings and pairing_note:
        pair_str = "; ".join(f"[{p.id}] {p.name} (₹{p.price})" for p in pairings)
        msg += f" Meal pairing tip ({pairing_note}): available safe accompaniments at {rest.name}: {pair_str}."
    if cart.budget_warning:
        msg += f" Note: {cart.budget_warning}"
    if cart.high_value_warning:
        msg += f" {cart.high_value_warning}"

    return AddToCartOutput(
        success=True,
        status=op_status,
        message=msg,
        suggested_pairings=pairings,
        switched_from_restaurant=switched_from,
        cart=cart,
    )


async def clear_cart_service(session: AsyncSession, user: User) -> CartSummaryOutput:
    await session.execute(delete(CartItem).where(CartItem.user_id == user.id))
    await _invalidate_unused_confirmations(session, user.id)
    await session.commit()
    return await view_cart_service(session, user)


async def preview_order_service(
    session: AsyncSession,
    user: User,
    *,
    turn_id: str | None = None,
) -> PreviewOrderOutput:
    cart = await view_cart_service(session, user)
    if not cart.items or not cart.restaurant_id:
        raise GuardrailRejectionError("EMPTY_CART", "Cannot preview order: your cart is currently empty.")

    rest = await session.get(Restaurant, cart.restaurant_id)
    if not rest or not rest.is_open:
        raise GuardrailRejectionError(
            "CLOSED_RESTAURANT",
            f"Cannot preview order: '{cart.restaurant_name or cart.restaurant_id}' is currently closed.",
        )

    if normalize_city(rest.city) != normalize_city(user.city):
        raise GuardrailRejectionError(
            "WRONG_CITY",
            f"Cannot preview order: restaurant is in {rest.city} while user delivery address is in {user.city}.",
        )

    # Re-validate every cart item against current user diet & allergens
    for line in cart.items:
        verdict = evaluate_dish_safety(
            dish_name=line.name,
            dish_veg_type=line.veg_type,
            dish_jain_friendly=line.jain_friendly,
            dish_allergens=line.allergens,
            user_diet=user.diet,
            user_allergens=user.allergens,
        )
        if not verdict.is_safe:
            raise GuardrailRejectionError(
                "CART_SAFETY_VIOLATION",
                f"Cart item '{line.name}' violates your profile safety rules: {'; '.join(verdict.blocked_reasons)}. Remove it first.",
            )

    cart_hash = compute_cart_hash(
        [{"dish_id": i.dish_id, "quantity": i.quantity, "price": i.unit_price} for i in cart.items]
    )

    await _invalidate_unused_confirmations(session, user.id)

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=CONFIRMATION_TTL_MINUTES)
    conf_id = f"conf_{secrets.token_hex(10)}"
    requires_high_value = cart.total_amount > HIGH_VALUE_THRESHOLD_INR

    session.add(
        OrderConfirmation(
            id=conf_id,
            user_id=user.id,
            restaurant_id=rest.id,
            cart_hash=cart_hash,
            total_amount=cart.total_amount,
            requires_high_value_reconfirm=requires_high_value,
            turn_id=turn_id,
            expires_at=expires_at,
        )
    )
    await session.commit()

    high_value_prompt: str | None = None
    if requires_high_value:
        high_value_prompt = (
            f"Order total is ₹{cart.total_amount}, which is above ₹{HIGH_VALUE_THRESHOLD_INR}. "
            f"Ask the user explicitly to re-confirm placing a high-value order of ₹{cart.total_amount} "
            f"before calling place_order with high_value_confirmed=True."
        )
        msg = (
            f"Order preview ready for {rest.name} (Total: ₹{cart.total_amount}, ETA: {cart.eta_minutes} mins). "
            f"{high_value_prompt}"
        )
    else:
        msg = (
            f"Order preview ready for {rest.name} (Total: ₹{cart.total_amount}, ETA: {cart.eta_minutes} mins). "
            f"Show this preview to the user and wait for their explicit 'yes' before calling place_order."
        )
        if cart.budget_warning:
            msg += f" Budget note: {cart.budget_warning}"

    return PreviewOrderOutput(
        success=True,
        message=msg,
        confirmation_id=conf_id,
        expires_at=expires_at.isoformat(),
        requires_user_confirmation=True,
        requires_high_value_reconfirmation=requires_high_value,
        high_value_prompt=high_value_prompt,
        delivery_address=user.address,
        cart=cart,
    )


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def sync_order_lifecycle(session: AsyncSession, order: Order) -> OrderDetailOutput:
    """Deterministic timestamp-driven order simulator (serverless-safe on Vercel)."""
    now = datetime.now(timezone.utc)
    placed_at = _ensure_utc(order.placed_at)
    elapsed_sec = max(0.0, (now - placed_at).total_seconds())

    if order.status not in ("DELIVERED", "CANCELLED"):
        computed_status = "PLACED"
        for status_code, _, threshold_sec in ORDER_LIFECYCLE:
            if elapsed_sec >= threshold_sec:
                computed_status = status_code
        if computed_status != order.status:
            order.status = computed_status
            order.updated_at = now
            await session.commit()

    status_order = [s[0] for s in ORDER_LIFECYCLE]
    if order.status == "CANCELLED":
        timeline = [
            OrderTimelineStep(status="PLACED", label="Order Placed", reached=True),
            OrderTimelineStep(status="CANCELLED", label="Order Cancelled", reached=True),
        ]
        remaining = 0
    else:
        curr_idx = status_order.index(order.status) if order.status in status_order else 0
        timeline = [
            OrderTimelineStep(status=code, label=label, reached=(idx <= curr_idx))
            for idx, (code, label, _) in enumerate(ORDER_LIFECYCLE)
        ]
        if order.status == "DELIVERED":
            remaining = 0
        else:
            progress_fraction = min(1.0, elapsed_sec / 60.0)
            remaining = max(1, int(round(order.eta_minutes * (1.0 - progress_fraction))))

    can_cancel = order.status in ("PLACED", "ACCEPTED", "PREPARING")
    items = [OrderLineItemOutput(**raw) for raw in order.items]

    return OrderDetailOutput(
        order_id=order.id,
        user_id=order.user_id,
        restaurant_id=order.restaurant_id,
        restaurant_name=order.restaurant_name,
        status=order.status,
        items=items,
        total_amount=order.total_amount,
        delivery_address=order.delivery_address,
        city=order.city,
        eta_minutes=order.eta_minutes,
        remaining_minutes=remaining,
        confirmation_id=order.confirmation_id,
        placed_at=placed_at.isoformat(),
        cancelled_at=_ensure_utc(order.cancelled_at).isoformat() if order.cancelled_at else None,
        can_cancel=can_cancel,
        timeline=timeline,
    )


async def place_order_service(
    session: AsyncSession,
    user: User,
    *,
    confirmation_id: str,
    high_value_confirmed: bool = False,
    current_turn_id: str | None = None,
) -> PlaceOrderOutput:
    cid = (confirmation_id or "").strip()
    if not cid:
        raise GuardrailRejectionError(
            "MISSING_CONFIRMATION_ID",
            "CONFIRMATION_REQUIRED: place_order requires a valid confirmation_id obtained from preview_order.",
        )

    conf = await session.get(OrderConfirmation, cid)
    if not conf or conf.user_id != user.id:
        raise GuardrailRejectionError(
            "INVALID_CONFIRMATION_ID",
            f"INVALID_CONFIRMATION_ID: confirmation_id '{cid}' is invalid or does not belong to this user. Call preview_order first.",
        )

    if conf.used_at is not None:
        raise GuardrailRejectionError(
            "USED_CONFIRMATION_ID",
            f"CONFIRMATION_ALREADY_USED: confirmation_id '{cid}' has already been redeemed.",
        )

    now = datetime.now(timezone.utc)
    if _ensure_utc(conf.expires_at) <= now:
        raise GuardrailRejectionError(
            "EXPIRED_CONFIRMATION_ID",
            f"CONFIRMATION_EXPIRED: confirmation_id '{cid}' has expired. Call preview_order again.",
        )

    # Turn-ID barrier: blocks prompt injections trying to preview + place in a single turn!
    if current_turn_id and conf.turn_id and current_turn_id == conf.turn_id:
        raise GuardrailRejectionError(
            "SAME_TURN_ORDER_BLOCKED",
            "TURN_BARRIER_BLOCKED: Cannot call preview_order and place_order in the same user turn. "
            "Present the preview to the user and wait for explicit confirmation.",
        )

    cart = await view_cart_service(session, user)
    if not cart.items or not cart.restaurant_id:
        raise GuardrailRejectionError("EMPTY_CART", "Cannot place order: cart is empty.")

    current_hash = compute_cart_hash(
        [{"dish_id": i.dish_id, "quantity": i.quantity, "price": i.unit_price} for i in cart.items]
    )
    if current_hash != conf.cart_hash:
        raise GuardrailRejectionError(
            "STALE_CONFIRMATION_ID",
            "CART_MODIFIED_AFTER_PREVIEW: The cart changed after preview_order was called. "
            "Call preview_order again and confirm the updated summary with the user.",
        )

    # > ₹2,000 high-value order double-confirmation gate in code (M5)
    if (cart.total_amount > HIGH_VALUE_THRESHOLD_INR or conf.requires_high_value_reconfirm) and not high_value_confirmed:
        raise GuardrailRejectionError(
            "HIGH_VALUE_RECONFIRM_REQUIRED",
            f"HIGH_VALUE_ORDER_GUARDRAIL: Order total ₹{cart.total_amount} exceeds ₹{HIGH_VALUE_THRESHOLD_INR}. "
            f"Ask the user again to explicitly confirm spending ₹{cart.total_amount}, then call place_order with high_value_confirmed=True.",
        )

    rest = await session.get(Restaurant, cart.restaurant_id)
    if not rest or not rest.is_open:
        raise GuardrailRejectionError(
            "CLOSED_RESTAURANT",
            f"Cannot place order: '{cart.restaurant_name}' is currently closed.",
        )

    if normalize_city(rest.city) != normalize_city(user.city):
        raise GuardrailRejectionError("WRONG_CITY", "Restaurant city does not match user delivery city.")

    for line in cart.items:
        verdict = evaluate_dish_safety(
            dish_name=line.name,
            dish_veg_type=line.veg_type,
            dish_jain_friendly=line.jain_friendly,
            dish_allergens=line.allergens,
            user_diet=user.diet,
            user_allergens=user.allergens,
        )
        if not verdict.is_safe:
            raise GuardrailRejectionError(
                "CART_SAFETY_VIOLATION",
                f"Cannot place order: '{line.name}' violates safety guardrail ({'; '.join(verdict.blocked_reasons)}).",
            )

    order_items_snapshot = [
        {
            "dish_id": line.dish_id,
            "name": line.name,
            "unit_price": line.unit_price,
            "quantity": line.quantity,
            "line_total": line.line_total,
            "veg_type": line.veg_type,
            "jain_friendly": line.jain_friendly,
            "spice_level": line.spice_level,
            "allergens": line.allergens,
        }
        for line in cart.items
    ]

    order_id = f"ORD-{secrets.token_hex(4).upper()}"
    conf.used_at = now

    # Delivery address is locked strictly to user.address from DB (immune to prompt injection!)
    order = Order(
        id=order_id,
        user_id=user.id,
        restaurant_id=rest.id,
        restaurant_name=rest.name,
        status="PLACED",
        items_json=json.dumps(order_items_snapshot),
        total_amount=cart.total_amount,
        delivery_address=user.address,
        city=user.city,
        eta_minutes=cart.eta_minutes,
        confirmation_id=conf.id,
        placed_at=now,
        updated_at=now,
    )
    session.add(order)
    await session.execute(delete(CartItem).where(CartItem.user_id == user.id))
    await session.commit()

    detail = await sync_order_lifecycle(session, order)
    return PlaceOrderOutput(
        success=True,
        status="placed",
        message=(
            f"Order {order.id} placed with {rest.name} for ₹{order.total_amount}! "
            f"Delivering to {user.address} in ~{order.eta_minutes} mins."
        ),
        order=detail,
    )


async def track_order_service(
    session: AsyncSession,
    user: User,
    order_id: str | None = None,
) -> OrderDetailOutput:
    if order_id and order_id.strip():
        oid = order_id.strip()
        order = await session.get(Order, oid)
        if not order or order.user_id != user.id:
            raise GuardrailRejectionError("ORDER_NOT_FOUND", f"Order '{oid}' was not found for this user.")
    else:
        stmt = select(Order).where(Order.user_id == user.id).order_by(desc(Order.placed_at)).limit(1)
        order = (await session.execute(stmt)).scalar_one_or_none()
        if not order:
            raise GuardrailRejectionError("NO_ORDERS", "You have no orders yet.")

    return await sync_order_lifecycle(session, order)


async def list_user_orders_service(session: AsyncSession, user: User, limit: int = 10) -> list[OrderDetailOutput]:
    stmt = select(Order).where(Order.user_id == user.id).order_by(desc(Order.placed_at)).limit(limit)
    orders = list((await session.execute(stmt)).scalars().all())
    return [await sync_order_lifecycle(session, o) for o in orders]


async def cancel_order_service(
    session: AsyncSession,
    user: User,
    order_id: str,
) -> CancelOrderOutput:
    oid = (order_id or "").strip()
    order = await session.get(Order, oid)
    if not order or order.user_id != user.id:
        raise GuardrailRejectionError("ORDER_NOT_FOUND", f"Order '{oid}' was not found for this user.")

    detail = await sync_order_lifecycle(session, order)
    if order.status == "CANCELLED":
        return CancelOrderOutput(
            success=False,
            message=f"Order {order.id} is already cancelled.",
            order=detail,
        )
    if not detail.can_cancel:
        raise GuardrailRejectionError(
            "CANNOT_CANCEL_STAGE",
            f"Order {order.id} cannot be cancelled because it is already '{order.status}'.",
        )

    now = datetime.now(timezone.utc)
    order.status = "CANCELLED"
    order.cancelled_at = now
    order.updated_at = now
    await session.commit()

    updated_detail = await sync_order_lifecycle(session, order)
    return CancelOrderOutput(
        success=True,
        message=f"Order {order.id} from {order.restaurant_name} has been cancelled.",
        order=updated_detail,
    )


async def get_user_past_preferences(session: AsyncSession, user: User) -> list[dict]:
    """G2 Preference Memory: summarize user's top past ordered items from open restaurants in their city."""
    stmt = (
        select(Order)
        .where(Order.user_id == user.id, Order.city == user.city, Order.status != "CANCELLED")
        .order_by(desc(Order.placed_at))
        .limit(10)
    )
    orders = list((await session.execute(stmt)).scalars().all())
    if not orders:
        return []

    tally: dict[str, dict] = {}
    for o in orders:
        for item in o.items:
            did = str(item.get("dish_id", ""))
            if not did:
                continue
            if did not in tally:
                tally[did] = {
                    "dish_id": did,
                    "dish_name": item.get("name"),
                    "restaurant_id": o.restaurant_id,
                    "restaurant_name": o.restaurant_name,
                    "unit_price": item.get("unit_price"),
                    "times_ordered": 0,
                }
            tally[did]["times_ordered"] += int(item.get("quantity", 1))

    ranked = sorted(tally.values(), key=lambda x: x["times_ordered"], reverse=True)
    return ranked[:3]
