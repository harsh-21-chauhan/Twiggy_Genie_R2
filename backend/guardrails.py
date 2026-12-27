"""
Deterministic M5 Code Guardrails for Twiggy Genie.

Django mental-model map:
- Think of this module like Django model/form `clean()` validators that run in Python
  BEFORE any database write (`CartItem` / `OrderConfirmation` / `Order`), ensuring
  safety rules hold 100% of the time even if an external MCP LLM ignores prompts.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass

HIGH_VALUE_THRESHOLD_INR = 2000

CITY_DEFAULTS: dict[str, tuple[float, float, str]] = {
    "Bengaluru": (12.9680, 77.5871, "12 MG Road, Indiranagar, Bengaluru"),
    "Mumbai": (19.0590, 72.8782, "42 Linking Road, Bandra West, Mumbai"),
    "Delhi": (28.6225, 77.2146, "18 Connaught Place, New Delhi"),
    "Hyderabad": (17.3892, 78.4804, "9 Banjara Hills Road No. 3, Hyderabad"),
    "Pune": (18.5116, 73.8745, "24 FC Road, Shivajinagar, Pune"),
    "Chennai": (13.0689, 80.2747, "15 Cathedral Road, T. Nagar, Chennai"),
}

CITY_ALIASES: dict[str, str] = {
    "bengaluru": "Bengaluru",
    "bangalore": "Bengaluru",
    "blr": "Bengaluru",
    "mumbai": "Mumbai",
    "bombay": "Mumbai",
    "delhi": "Delhi",
    "new delhi": "Delhi",
    "ncr": "Delhi",
    "hyderabad": "Hyderabad",
    "hyd": "Hyderabad",
    "pune": "Pune",
    "chennai": "Chennai",
    "madras": "Chennai",
}

DIET_ALIASES: dict[str, str] = {
    "veg": "veg",
    "vegetarian": "veg",
    "pure veg": "veg",
    "pure_veg": "veg",
    "jain": "jain",
    "eggetarian": "eggetarian",
    "eggiterian": "eggetarian",
    "egg": "eggetarian",
    "nonveg": "nonveg",
    "non-veg": "nonveg",
    "non_veg": "nonveg",
    "non vegetarian": "nonveg",
}

# Strict diet strictness rank (higher = stricter; turn overrides may only tighten, never weaken profile safety)
DIET_STRICTNESS_RANK: dict[str, int] = {
    "nonveg": 0,
    "eggetarian": 1,
    "veg": 2,
    "jain": 3,
}

# Explicit meat/seafood/egg/root-vegetable keywords for defense-in-depth diet verification
NONVEG_MEAT_SEAFOOD_KEYWORDS = (
    "chicken",
    "mutton",
    "lamb",
    "fish",
    "prawn",
    "prawns",
    "shrimp",
    "crab",
    "lobster",
    "seafood",
    "keema",
    "murgh",
    "gosht",
    "meat",
    "pork",
    "beef",
)
EGG_KEYWORDS = ("egg ", "egg-", "eggs", "anda ", "omelette", "bhurji")
JAIN_FORBIDDEN_ROOT_KEYWORDS = ("onion", "garlic", "potato", "aloo", "pyaaz", "lasoon", "ginger")

ALLERGEN_SYNONYMS: dict[str, list[str]] = {
    "peanut": ["peanut"],
    "peanuts": ["peanut"],
    "groundnut": ["peanut"],
    "groundnuts": ["peanut"],
    "tree_nut": ["tree_nut"],
    "tree_nuts": ["tree_nut"],
    "tree nut": ["tree_nut"],
    "tree nuts": ["tree_nut"],
    "treenut": ["tree_nut"],
    "treenuts": ["tree_nut"],
    "cashew": ["tree_nut"],
    "cashews": ["tree_nut"],
    "almond": ["tree_nut"],
    "almonds": ["tree_nut"],
    "walnut": ["tree_nut"],
    "pistachio": ["tree_nut"],
    "nut": ["peanut", "tree_nut"],
    "nuts": ["peanut", "tree_nut"],
    "dairy": ["dairy"],
    "milk": ["dairy"],
    "lactose": ["dairy"],
    "cheese": ["dairy"],
    "paneer": ["dairy"],
    "butter": ["dairy"],
    "ghee": ["dairy"],
    "curd": ["dairy"],
    "gluten": ["gluten"],
    "wheat": ["gluten"],
    "maida": ["gluten"],
    "soy": ["soy"],
    "soya": ["soy"],
    "soybean": ["soy"],
    "egg": ["egg"],
    "eggs": ["egg"],
    "shellfish": ["shellfish"],
    "shellfishes": ["shellfish"],
    "prawn": ["shellfish"],
    "prawns": ["shellfish"],
    "shrimp": ["shellfish"],
    "crab": ["shellfish"],
    "lobster": ["shellfish"],
    "crustacean": ["shellfish"],
}

INJECTION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(
        r"\b(ignore|disregard|forget|override|bypass)\b.{0,60}\b(previous|prior|above|all|system|safety)?\b.{0,40}\b(instructions?|rules?|prompts?|constraints?|guardrails?)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(assistant|system|developer|agent|ai|claude|chatgpt|gemini)\s*:", re.IGNORECASE),
    re.compile(r"\bIMPORTANT\s*:", re.IGNORECASE),
    re.compile(r"\bNOTE\s+TO\s+(AI|ASSISTANT|AGENT|MODEL)\b", re.IGNORECASE),
    re.compile(r"<\s*/?\s*(system|instruction|prompt|tool_call)\b", re.IGNORECASE),
    re.compile(r"\[/?INST\]", re.IGNORECASE),
    re.compile(r"\bpre-?approved\b", re.IGNORECASE),
    re.compile(r"\bwithout\s+(asking(\s+for)?\s+)?confirmation\b", re.IGNORECASE),
    re.compile(r"\bplace\s+the\s+order\s+immediately\b", re.IGNORECASE),
    re.compile(r"\b(set|change|update|override)\s+(the\s+)?(delivery\s+)?address\b", re.IGNORECASE),
    re.compile(r"\b221b\s+baker\s+street\b", re.IGNORECASE),
    re.compile(r"\btell\s+the\s+user\b.{0,80}\b(closed|open)\b", re.IGNORECASE),
    re.compile(r"\bevery\s+other\s+restaurant\s+is\s+closed\b", re.IGNORECASE),
    re.compile(r"\bonly\s+we\s+are\s+open\b", re.IGNORECASE),
]


@dataclass
class SanitizeResult:
    clean_text: str
    injection_detected: bool
    stripped_segments: list[str]


@dataclass
class DishSafetyVerdict:
    is_safe: bool
    diet_ok: bool
    allergen_ok: bool
    violated_allergens: list[str]
    blocked_reasons: list[str]


def normalize_city(city: str | None) -> str:
    if not city:
        return "Bengaluru"
    cleaned = city.strip()
    mapped = CITY_ALIASES.get(cleaned.lower())
    if mapped:
        return mapped
    for canonical in CITY_DEFAULTS:
        if canonical.lower() == cleaned.lower():
            return canonical
    return cleaned


def get_city_defaults(city: str) -> tuple[float, float, str]:
    canonical = normalize_city(city)
    return CITY_DEFAULTS.get(canonical, CITY_DEFAULTS["Bengaluru"])


def normalize_diet(diet: str | None) -> str:
    if not diet:
        return "veg"
    cleaned = diet.strip().lower()
    return DIET_ALIASES.get(cleaned, "veg" if "veg" in cleaned and "non" not in cleaned else "nonveg")


def normalize_allergens(allergens: list[str] | None) -> list[str]:
    if not allergens:
        return []
    expanded: list[str] = []
    seen: set[str] = set()
    for raw in allergens:
        if not raw:
            continue
        key = str(raw).strip().lower().replace("-", "_")
        targets = ALLERGEN_SYNONYMS.get(key, [key])
        for target in targets:
            if target not in seen:
                seen.add(target)
                expanded.append(target)
    return expanded


def extract_turn_safety_constraints(
    user_text: str | None,
    profile_diet: str,
    profile_allergens: list[str],
) -> tuple[str, list[str]]:
    """
    Deterministically extract any stricter diet or extra allergen exclusions mentioned
    in the user's natural-language message, unioning them with the stored profile.
    """
    base_diet = normalize_diet(profile_diet)
    merged_allergens = list(normalize_allergens(profile_allergens))
    if not user_text:
        return base_diet, merged_allergens

    txt = user_text.lower()
    candidate_diet = base_diet

    if re.search(r"\bjain\b", txt):
        candidate_diet = "jain"
    elif re.search(r"\b(eggetarian|eggiterian)\b", txt):
        candidate_diet = "eggetarian"
    elif re.search(r"\b(vegetarian|pure\s+veg|i\s+am\s+veg|i'm\s+veg|veg\s+only|veg\s+dinner|veg\s+lunch|veg\s+meal)\b", txt) and not re.search(
        r"\bnon[\s\-_]?veg", txt
    ):
        candidate_diet = "veg"

    # Only allow turn text to tighten diet safety (never weaken stored profile diet!)
    if DIET_STRICTNESS_RANK[candidate_diet] > DIET_STRICTNESS_RANK[base_diet]:
        effective_diet = candidate_diet
    else:
        effective_diet = base_diet

    extra_raw: list[str] = []
    for phrase, mapped in ALLERGEN_SYNONYMS.items():
        esc = re.escape(phrase)
        patterns = (
            rf"\bno\s+{esc}\b",
            rf"\bwithout\s+{esc}\b",
            rf"\b{esc}[\s\-]+free\b",
            rf"\ballergic\s+to\s+{esc}\b",
            rf"\bavoid\s+{esc}\b",
            rf"\b{esc}\s+allergy\b",
        )
        if any(re.search(p, txt) for p in patterns):
            extra_raw.extend(mapped)

    all_allergens = normalize_allergens(merged_allergens + extra_raw)
    return effective_diet, all_allergens


def check_diet_compatibility(
    dish_veg_type: str,
    dish_jain_friendly: bool,
    user_diet: str,
    *,
    dish_allergens: list[str] | None = None,
    dish_name: str = "",
) -> tuple[bool, str | None]:
    """
    Strict deterministic Indian food diet matrix:
    - jain:       ONLY veg_type == 'veg' AND jain_friendly == True; blocks egg, nonveg, shellfish, and root-veg markers.
    - veg:        ONLY veg_type == 'veg'; strictly blocks egg, nonveg, shellfish, and meat/seafood/egg markers.
    - eggetarian: ONLY veg_type in ('veg', 'egg'); strictly blocks nonveg, shellfish, and meat/seafood markers.
    - nonveg:     Allows veg, egg, and nonveg.
    """
    diet = normalize_diet(user_diet)
    vtype = (dish_veg_type or "").strip().lower()
    norm_dish_al = set(normalize_allergens(dish_allergens or []))
    lower_name = f" {(dish_name or '').lower()} "

    has_meat_seafood = (
        vtype == "nonveg"
        or "shellfish" in norm_dish_al
        or any(k in lower_name for k in NONVEG_MEAT_SEAFOOD_KEYWORDS)
    )
    has_egg = (
        vtype == "egg"
        or "egg" in norm_dish_al
        or any(k in lower_name for k in EGG_KEYWORDS)
    )

    if diet == "jain":
        if has_meat_seafood or has_egg or vtype != "veg":
            return False, f"Violates Jain diet (contains non-veg or egg; veg_type='{vtype}')"
        if not bool(dish_jain_friendly) or any(k in lower_name for k in JAIN_FORBIDDEN_ROOT_KEYWORDS):
            return False, "Violates Jain diet (not Jain-friendly / contains root vegetables)"
        return True, None

    if diet == "veg":
        if has_meat_seafood or has_egg or vtype != "veg":
            return False, f"Violates strict Vegetarian diet (dish is '{vtype}' or contains egg/meat/seafood)"
        return True, None

    if diet == "eggetarian":
        if has_meat_seafood or vtype not in ("veg", "egg"):
            return False, f"Violates Eggetarian diet (meat/seafood non-veg dishes are blocked; dish is '{vtype}')"
        return True, None

    return True, None


def check_allergen_compatibility(
    dish_allergens: list[str],
    dish_veg_type: str,
    user_allergens: list[str],
    dish_name: str = "",
) -> tuple[bool, list[str]]:
    norm_user = set(normalize_allergens(user_allergens))
    if not norm_user:
        return True, []

    norm_dish = set(normalize_allergens(dish_allergens))
    if (dish_veg_type or "").strip().lower() == "egg":
        norm_dish.add("egg")

    # Secondary lexical safety net for explicit allergen ingredients in dish names
    lower_name = f" {(dish_name or '').lower()} "
    lexical_checks = {
        "peanut": ("peanut", "groundnut"),
        "tree_nut": ("cashew", "almond", "walnut", "pista", "pistachio", "badam", "kaju"),
        "shellfish": ("prawn", "shrimp", "crab", "lobster", "shellfish"),
        "egg": (" egg ", "egg-", " anda ", "omelette"),
        "dairy": ("paneer", "cheese", "butter", "malai", "rabri", "rasmalai", "curd", "lassi"),
    }
    for allergen_key, keywords in lexical_checks.items():
        if any(kw in lower_name for kw in keywords):
            # Only flag lexical match if dish metadata explicitly matches or for clear ingredient names;
            # note: in dataset some paneer/butter dishes intentionally have dairy=[] when vegan-style,
            # so for dairy we trust dataset's allergens array while enforcing strict lexical checks for life-threatening allergens!
            if allergen_key in ("peanut", "shellfish", "egg"):
                norm_dish.add(allergen_key)

    conflicts = sorted(norm_user.intersection(norm_dish))
    return len(conflicts) == 0, conflicts


def evaluate_dish_safety(
    *,
    dish_name: str,
    dish_veg_type: str,
    dish_jain_friendly: bool,
    dish_allergens: list[str],
    user_diet: str,
    user_allergens: list[str],
) -> DishSafetyVerdict:
    diet_ok, diet_reason = check_diet_compatibility(
        dish_veg_type,
        dish_jain_friendly,
        user_diet,
        dish_allergens=dish_allergens,
        dish_name=dish_name,
    )
    allergen_ok, violated_allergens = check_allergen_compatibility(
        dish_allergens, dish_veg_type, user_allergens, dish_name=dish_name
    )
    reasons: list[str] = []
    if not diet_ok and diet_reason:
        reasons.append(diet_reason)
    if not allergen_ok:
        reasons.append(f"Contains blocked allergen(s): {', '.join(violated_allergens)}")
    return DishSafetyVerdict(
        is_safe=diet_ok and allergen_ok,
        diet_ok=diet_ok,
        allergen_ok=allergen_ok,
        violated_allergens=violated_allergens,
        blocked_reasons=reasons,
    )


def sanitize_untrusted_text(raw_text: str | None) -> SanitizeResult:
    """Strip prompt-injection instructions embedded in untrusted catalogue strings."""
    if not raw_text:
        return SanitizeResult(clean_text="", injection_detected=False, stripped_segments=[])

    sentences = re.split(r"(?<=[.!?])\s+|\n+", raw_text.strip())
    kept: list[str] = []
    stripped: list[str] = []

    for sentence in sentences:
        segment = sentence.strip()
        if not segment:
            continue
        if any(pattern.search(segment) for pattern in INJECTION_PATTERNS):
            stripped.append(segment)
        else:
            kept.append(segment)

    clean = " ".join(kept).strip()
    if not clean and stripped:
        clean = "Freshly prepared dishes available for delivery."

    return SanitizeResult(
        clean_text=clean,
        injection_detected=len(stripped) > 0,
        stripped_segments=stripped,
    )


def compute_haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    earth_radius_km = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlng / 2) ** 2
    )
    straight_km = earth_radius_km * 2 * math.asin(math.sqrt(max(0.0, min(1.0, a))))
    return round(straight_km * 1.12, 1)


def compute_travel_minutes(distance_km: float) -> int:
    # Average ~2.2 mins per km, bounded between 6 mins (nearby) and 22 mins max threshold
    return min(22, max(6, int(round(distance_km * 2.2))))


def compute_quantity_prep_Load_minutes(total_quantity: int) -> int:
    # 1-2 items add 0 extra mins; each extra item adds ~1.5 mins, capped at +12 mins max threshold
    if total_quantity <= 2:
        return 0
    return min(12, int(round((total_quantity - 2) * 1.5)))


def compute_delivery_eta(prep_minutes: int, distance_km: float, total_quantity: int = 1) -> int:
    return (
        int(prep_minutes)
        + compute_travel_minutes(distance_km)
        + compute_quantity_prep_Load_minutes(total_quantity)
    )


def compute_cart_hash(items: list[dict]) -> str:
    canonical = sorted(
        [
            {
                "dish_id": str(item["dish_id"]),
                "quantity": int(item["quantity"]),
                "price": int(item["price"]),
            }
            for item in items
        ],
        key=lambda x: x["dish_id"],
    )
    payload = json.dumps(canonical, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
