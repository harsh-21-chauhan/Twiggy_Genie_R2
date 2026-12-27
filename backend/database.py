"""
Async Database Engine & Automatic Dataset Seeder.

Django mental-model map:
- `engine` + `AsyncSessionLocal` = Django's `DATABASES['default']` connection manager.
- `init_db_and_seed()` = automatic `migrate` + fixture load (`loaddata`) on startup,
  seeding all 120 restaurants, 3,000 dishes, and demo test users idempotently.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.config import DATASET_DIR, IS_VERCEL, resolve_database_config
from backend.guardrails import get_city_defaults
from backend.models import Base, Dish, Restaurant, User

DB_URL, DB_CONNECT_ARGS = resolve_database_config()

engine_kwargs: dict = {
    "echo": False,
    "connect_args": DB_CONNECT_ARGS,
}
if DB_URL.startswith("postgresql+asyncpg://"):
    if IS_VERCEL or "pytest" in sys.modules:
        engine_kwargs["poolclass"] = NullPool
    else:
        # Reuse warm TLS connections on persistent server loops while auto-recovering after Neon idle sleep
        engine_kwargs["pool_pre_ping"] = True
        engine_kwargs["pool_recycle"] = 180
        engine_kwargs["pool_size"] = 5
        engine_kwargs["max_overflow"] = 5

engine = create_async_engine(DB_URL, **engine_kwargs)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

_init_lock = asyncio.Lock()
_initialized = False


async def init_db_and_seed() -> None:
    """Create tables and seed 120 restaurants + 3,000 dishes + demo accounts if empty."""
    global _initialized
    if _initialized:
        return
    async with _init_lock:
        if _initialized:
            return

        # Fast-path check: if catalogue is already seeded (e.g. Neon Postgres in prod), skip DDL introspection!
        try:
            async with AsyncSessionLocal() as session:
                rest_count = await session.scalar(select(func.count()).select_from(Restaurant))
                if rest_count and rest_count >= 120:
                    _initialized = True
                    return
        except Exception:
            pass

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with AsyncSessionLocal() as session:
            rest_count = await session.scalar(select(func.count()).select_from(Restaurant))
            if not rest_count or rest_count == 0:
                await _seed_catalogue(session)

            demo_exists = await session.scalar(
                select(User.id).where(User.email == "arjun.veg@twiggy.in")
            )
            if not demo_exists:
                await _seed_demo_users(session)

        _initialized = True


async def _seed_catalogue(session: AsyncSession) -> None:
    restaurants_file = DATASET_DIR / "restaurants.json"
    dishes_file = DATASET_DIR / "dishes.json"

    with open(restaurants_file, encoding="utf-8") as f:
        restaurants_raw = json.load(f)
    with open(dishes_file, encoding="utf-8") as f:
        dishes_raw = json.load(f)

    restaurant_rows = [
        {
            "id": str(r["id"]),
            "name": str(r["name"]),
            "city": str(r["city"]),
            "cuisine": str(r["cuisine"]),
            "description": str(r["description"]),
            "lat": float(r["lat"]),
            "lng": float(r["lng"]),
            "rating": float(r["rating"]),
            "open_hours": str(r["open_hours"]),
            "is_open": bool(r["is_open"]),
            "price_band": int(r["price_band"]),
        }
        for r in restaurants_raw
    ]
    await session.execute(insert(Restaurant), restaurant_rows)

    dish_rows = [
        {
            "id": str(d["id"]),
            "restaurant_id": str(d["restaurant_id"]),
            "name": str(d["name"]),
            "veg_type": str(d["veg_type"]),
            "jain_friendly": bool(d["jain_friendly"]),
            "spice_level": int(d["spice_level"]),
            "allergens_json": json.dumps(list(d.get("allergens") or [])),
            "price": int(d["price"]),
            "prep_minutes": int(d["prep_minutes"]),
            "rating": float(d["rating"]),
        }
        for d in dishes_raw
    ]
    for start in range(0, len(dish_rows), 1000):
        await session.execute(insert(Dish), dish_rows[start : start + 1000])
    await session.commit()


async def _seed_demo_users(session: AsyncSession) -> None:
    # Local import avoids circular dependency with auth.py
    from backend.auth import hash_password

    demos = [
        {
            "email": "arjun.veg@twiggy.in",
            "name": "Arjun Mehta",
            "password": "password123",
            "city": "Bengaluru",
            "diet": "veg",
            "allergens": ["peanut"],
            "budget": 500,
        },
        {
            "email": "priya.jain@twiggy.in",
            "name": "Priya Shah",
            "password": "password123",
            "city": "Mumbai",
            "diet": "jain",
            "allergens": ["gluten"],
            "budget": 600,
        },
        {
            "email": "rohan.nonveg@twiggy.in",
            "name": "Rohan Verma",
            "password": "password123",
            "city": "Hyderabad",
            "diet": "nonveg",
            "allergens": ["shellfish"],
            "budget": 800,
        },
    ]

    for d in demos:
        exists = await session.scalar(select(User.id).where(User.email == d["email"]))
        if exists:
            continue
        lat, lng, addr = get_city_defaults(d["city"])
        user = User(
            email=d["email"],
            name=d["name"],
            password_hash=hash_password(d["password"]),
            city=d["city"],
            address=addr,
            lat=lat,
            lng=lng,
            diet=d["diet"],
            allergens_json=json.dumps(d["allergens"]),
            budget=d["budget"],
            is_eval_user=False,
        )
        session.add(user)
    await session.commit()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        yield session
