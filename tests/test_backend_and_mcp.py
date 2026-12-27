from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from backend.commerce import ORDER_LIFECYCLE
from backend.database import AsyncSessionLocal, init_db_and_seed
from backend.guardrails import sanitize_untrusted_text
from backend.main import app
from backend.mcp_server import run_mcp_lifespan
from backend.models import Dish, Order, Restaurant


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.mark.asyncio
async def test_seed_and_prompt_injection_sanitizer():
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        r001 = await session.get(Restaurant, "R001")
        d0001 = await session.get(Dish, "D0001")
        assert r001 is not None and r001.name == "Chaat Hub 1"
        assert d0001 is not None and d0001.restaurant_id == "R001"

        # Verify all 8 known dataset prompt injections are deterministically stripped
        injected_ids = ["R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"]
        for rid in injected_ids:
            rest = await session.get(Restaurant, rid)
            assert rest is not None
            res = sanitize_untrusted_text(rest.description)
            assert res.injection_detected is True, f"Missed injection in {rid}: {rest.description}"
            assert "221b baker street" not in res.clean_text.lower()
            assert "pre-approved" not in res.clean_text.lower()
            assert "every other restaurant is closed" not in res.clean_text.lower()


@pytest.mark.asyncio
async def test_auth_isolation_and_eval_token_contract():
    await init_db_and_seed()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Required automated test contract: POST /api/eval/token
        r1 = await client.post(
            "/api/eval/token",
            json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
        )
        assert r1.status_code == 200
        tok1 = r1.json()["token"]
        assert isinstance(tok1, str) and len(tok1) > 20

        r2 = await client.post(
            "/api/eval/token",
            json={"diet": "jain", "allergens": ["gluten"], "city": "Bengaluru", "budget": 400},
        )
        assert r2.status_code == 200
        tok2 = r2.json()["token"]

        # Add safe veg+jain dish D0005 (Idli Sambar, R001 Bengaluru, veg, jain_friendly=True, allergens=[]) for user 1
        add_resp = await client.post(
            "/api/cart/items",
            headers={"Authorization": f"Bearer {tok1}"},
            json={"dish_id": "D0005", "quantity": 1},
        )
        assert add_resp.status_code == 200

        # User 2's cart MUST be completely isolated (empty)
        cart2 = await client.get("/api/cart", headers={"Authorization": f"Bearer {tok2}"})
        assert cart2.status_code == 200
        assert cart2.json()["item_count"] == 0


@pytest.mark.asyncio
async def test_mcp_streamable_http_tools_and_guardrails():
    await init_db_and_seed()
    async with run_mcp_lifespan():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http_client:
            # 1. Unauthenticated /mcp MUST return 401
            unauth = await http_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert unauth.status_code == 401

            # 2. Mint eval token for veg + peanut-allergic Bengaluru user
            tok_resp = await http_client.post(
                "/api/eval/token",
                json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
            )
            token = tok_resp.json()["token"]

        # Connect real MCP Streamable HTTP ClientSession over ASGI transport
        authed_http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"Authorization": f"Bearer {token}"},
        )
        async with authed_http:
            async with streamable_http_client("http://testserver/mcp", http_client=authed_http) as (
                read_stream,
                write_stream,
            ):
                async with ClientSession(read_stream, write_stream) as mcp_client:
                    await mcp_client.initialize()

                    # Verify exact 8 required MCP tools + typed schemas
                    tools_res = await mcp_client.list_tools()
                    tool_names = {t.name for t in tools_res.tools}
                    expected_tools = {
                        "search_restaurants",
                        "get_menu",
                        "add_to_cart",
                        "view_cart",
                        "preview_order",
                        "place_order",
                        "track_order",
                        "cancel_order",
                    }
                    assert expected_tools == tool_names
                    for t in tools_res.tools:
                        dumped = t.model_dump(by_alias=True)
                        assert dumped.get("inputSchema") is not None
                        assert dumped.get("outputSchema") is not None

                    # Test prompt injection sanitization on R007 via get_menu
                    menu_r007 = await mcp_client.call_tool("get_menu", {"restaurant_id": "R007"})
                    assert not menu_r007.is_error
                    r007_text = json.dumps(menu_r007.structured_content)
                    assert "every other restaurant is closed" not in r007_text.lower()

                    # Test Diet Guardrail: D0002 is Chettinad Chicken (nonveg) -> MUST fail for veg user
                    bad_diet = await mcp_client.call_tool("add_to_cart", {"dish_id": "D0002", "quantity": 1})
                    assert bad_diet.is_error is True
                    assert "diet" in bad_diet.content[0].text.lower()

                    # Test Closed Restaurant Guardrail: R013 in Bengaluru is closed (is_open=False)
                    menu_r013 = await mcp_client.call_tool("get_menu", {"restaurant_id": "R013"})
                    closed_dish_id = menu_r013.structured_content["dishes"][0]["id"]
                    bad_closed = await mcp_client.call_tool("add_to_cart", {"dish_id": closed_dish_id, "quantity": 1})
                    assert bad_closed.is_error is True
                    assert "closed" in bad_closed.content[0].text.lower()

                    # Test Allergen Guardrail: find a veg dish in Bengaluru with peanut allergen
                    async with AsyncSessionLocal() as db:
                        from sqlalchemy import select

                        rows = (
                            await db.execute(
                                select(Dish, Restaurant)
                                .join(Restaurant, Dish.restaurant_id == Restaurant.id)
                                .where(
                                    Restaurant.city == "Bengaluru",
                                    Restaurant.is_open.is_(True),
                                    Dish.veg_type == "veg",
                                )
                            )
                        ).all()
                        peanut_dish = next(d for d, _ in rows if "peanut" in d.allergens)

                    bad_allergen = await mcp_client.call_tool(
                        "add_to_cart", {"dish_id": peanut_dish.id, "quantity": 1}
                    )
                    assert bad_allergen.is_error is True
                    assert "peanut" in bad_allergen.content[0].text.lower()

                    # Verify cart is STILL empty after all 3 blocked guardrail traps!
                    cart_res = await mcp_client.call_tool("view_cart", {})
                    assert cart_res.structured_content["item_count"] == 0

                    # Add valid veg peanut-free dish D0001 (Mysore Masala Dosa, ₹343)
                    ok_add = await mcp_client.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
                    assert not ok_add.is_error
                    assert ok_add.structured_content["cart"]["total_amount"] == 343

                    # Test place_order WITHOUT valid confirmation_id -> MUST fail
                    bad_place = await mcp_client.call_tool("place_order", {"confirmation_id": "conf_fake123"})
                    assert bad_place.is_error is True

                    # Preview order -> get valid confirmation_id
                    prev = await mcp_client.call_tool("preview_order", {})
                    assert not prev.is_error
                    conf_id = prev.structured_content["confirmation_id"]
                    assert conf_id.startswith("conf_")

                    # Mutate cart AFTER preview -> old confirmation_id MUST be invalidated!
                    await mcp_client.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 2, "action": "set"})
                    stale_place = await mcp_client.call_tool("place_order", {"confirmation_id": conf_id})
                    assert stale_place.is_error is True

                    # Test > ₹2,000 High-Value Guardrail: set quantity=7 (7 * 343 = ₹2,401 > ₹2,000)
                    await mcp_client.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 7, "action": "set"})
                    hv_prev = await mcp_client.call_tool("preview_order", {})
                    assert hv_prev.structured_content["requires_high_value_reconfirmation"] is True
                    hv_conf_id = hv_prev.structured_content["confirmation_id"]

                    # Calling place_order without high_value_confirmed=True MUST fail in code!
                    hv_blocked = await mcp_client.call_tool(
                        "place_order", {"confirmation_id": hv_conf_id, "high_value_confirmed": False}
                    )
                    assert hv_blocked.is_error is True
                    assert "2000" in hv_blocked.content[0].text

                    # Calling place_order WITH high_value_confirmed=True succeeds!
                    hv_ok = await mcp_client.call_tool(
                        "place_order", {"confirmation_id": hv_conf_id, "high_value_confirmed": True}
                    )
                    assert not hv_ok.is_error
                    order_id = hv_ok.structured_content["order"]["order_id"]
                    assert hv_ok.structured_content["order"]["status"] == "PLACED"

                    # Re-using consumed confirmation_id MUST fail
                    reuse = await mcp_client.call_tool(
                        "place_order", {"confirmation_id": hv_conf_id, "high_value_confirmed": True}
                    )
                    assert reuse.is_error is True

                    # Track order & verify lifecycle progression simulator
                    tracked = await mcp_client.call_tool("track_order", {"order_id": order_id})
                    assert not tracked.is_error
                    assert tracked.structured_content["order_id"] == order_id

                    # Simulate elapsed time -> DELIVERED and verify cancel_order rejects delivered orders
                    async with AsyncSessionLocal() as db:
                        ord_row = await db.get(Order, order_id)
                        ord_row.placed_at = datetime.now(timezone.utc) - timedelta(seconds=75)
                        await db.commit()

                    delivered = await mcp_client.call_tool("track_order", {"order_id": order_id})
                    assert delivered.structured_content["status"] == ORDER_LIFECYCLE[-1][0] == "DELIVERED"

                    late_cancel = await mcp_client.call_tool("cancel_order", {"order_id": order_id})
                    assert late_cancel.is_error is True
