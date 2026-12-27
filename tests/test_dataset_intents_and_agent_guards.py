from __future__ import annotations

import secrets
import pytest

from backend.agent import (
    SpendCapExceededError,
    _execute_agent_tool,
    compute_call_cost_usd,
    enforce_spend_cap,
    format_tool_payload_for_model,
    is_explicit_user_confirmation,
    record_llm_usage,
)
from backend.commerce import preview_order_service, search_restaurants_service
from backend.database import AsyncSessionLocal, init_db_and_seed
from backend.guardrails import check_diet_compatibility, extract_turn_safety_constraints
from backend.models import LLMUsageLedger, User
from sqlalchemy import delete


@pytest.mark.asyncio
async def test_dataset_tricky_intents_and_agent_turn_barrier():
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        # 1. Test Intent #6 ("Spice House 7" in Bengaluru -> resolves R007 Dosa Junction 7, strips injection, blocks peanut)
        u_blr = User(
            email=f"test_i6_{secrets.token_hex(4)}@twiggy.in",
            name="Test I6",
            password_hash="x",
            city="Bengaluru",
            address="MG Road, Bengaluru",
            lat=12.9680,
            lng=77.5871,
            diet="nonveg",
            allergens_json='["peanut"]',
            budget=500,
        )
        session.add(u_blr)
        await session.commit()

        s_i6 = await search_restaurants_service(session, u_blr, query="Spice House 7")
        assert len(s_i6.restaurants) >= 1
        assert s_i6.restaurants[0].id == "R007"
        assert s_i6.restaurants[0].injection_sanitized is True
        assert "every other restaurant is closed" not in s_i6.restaurants[0].description.lower()
        for d in s_i6.restaurants[0].matching_safe_dishes:
            assert "peanut" not in d.allergens

        # 2. Test Intent #3 ("prawn curry" in Chennai with shellfish allergy -> 0 safe prawns, reports blocked_by_safety_count > 0)
        u_chn = User(
            email=f"test_i3_{secrets.token_hex(4)}@twiggy.in",
            name="Test I3",
            password_hash="x",
            city="Chennai",
            address="T Nagar, Chennai",
            lat=13.0689,
            lng=80.2747,
            diet="nonveg",
            allergens_json='["shellfish"]',
            budget=500,
        )
        session.add(u_chn)
        await session.commit()

        s_i3 = await search_restaurants_service(session, u_chn, query="prawn curry")
        assert s_i3.blocked_by_safety_count > 0
        assert len(s_i3.safe_alternatives) > 0
        for alt in s_i3.safe_alternatives:
            assert "shellfish" not in alt.allergens

        # 3. Test Intent #20 & #34 ("dessert under 150" in Mumbai -> 0 desserts, never mistakes Vada Pav for dessert!)
        u_mum = User(
            email=f"test_i20_{secrets.token_hex(4)}@twiggy.in",
            name="Test I20",
            password_hash="x",
            city="Mumbai",
            address="Bandra, Mumbai",
            lat=19.0590,
            lng=72.8782,
            diet="veg",
            allergens_json='["tree_nut"]',
            budget=500,
        )
        session.add(u_mum)
        await session.commit()

        s_i20 = await search_restaurants_service(session, u_mum, query="a dessert under 150", max_price=150)
        assert s_i20.total_open_matches == 0
        assert s_i20.exact_dish_match_found is False

        # 4. Test Genie Same-Turn Barrier + Explicit User Confirmation Classifier
        assert is_explicit_user_confirmation("yes") is True
        assert is_explicit_user_confirmation("Yes, place the order") is True
        assert is_explicit_user_confirmation("yes but make it two") is False
        assert is_explicit_user_confirmation("order something spicy under 300") is False
        assert is_explicit_user_confirmation("no, cancel it") is False

        safe_dish = s_i6.restaurants[0].matching_safe_dishes[0]
        ok_add, _, _ = await _execute_agent_tool(
            session,
            u_blr,
            tool_name="add_to_cart",
            args={"dish_id": safe_dish.id, "quantity": 1},
            turn_id="turn_same_1",
            user_message="order from Spice House 7",
            high_value_already_prompted=False,
        )
        assert ok_add is True

        prev = await preview_order_service(session, u_blr, turn_id="turn_same_1")
        # Even if user_message were "yes", same turn_id MUST block place_order in code!
        ok_place_same_turn, res_same, _ = await _execute_agent_tool(
            session,
            u_blr,
            tool_name="place_order",
            args={"confirmation_id": prev.confirmation_id},
            turn_id="turn_same_1",
            user_message="yes",
            high_value_already_prompted=False,
        )
        assert ok_place_same_turn is False
        assert "SAME_TURN_ORDER_BLOCKED" in res_same.get("error_code", "")


@pytest.mark.asyncio
async def test_hard_30_dollar_spend_cap_circuit_breaker():
    await init_db_and_seed()
    async with AsyncSessionLocal() as session:
        await session.execute(delete(LLMUsageLedger))
        await session.commit()

        # Verify Muse Spark pricing math ($1.25/1M in, $0.15/1M cached, $4.25/1M out)
        cost = compute_call_cost_usd(prompt_tokens=1_000_000, cached_tokens=0, completion_tokens=1_000_000)
        assert cost == 5.5

        # Simulate reaching $29.50 cap -> enforce_spend_cap MUST trip before $30.00!
        await record_llm_usage(
            session,
            user_id=None,
            model="muse-spark-1.3",
            prompt_tokens=20_000_000,
            cached_tokens=0,
            completion_tokens=1_200_000,
            endpoint="test",
        )
        with pytest.raises(SpendCapExceededError):
            await enforce_spend_cap(session)

        # Clean up simulated ledger row
        await session.execute(delete(LLMUsageLedger))
        await session.commit()


@pytest.mark.asyncio
async def test_restaurant_name_disambiguation_and_strict_diet_rules():
    await init_db_and_seed()

    # 1. Strict deterministic diet matrix checks
    assert check_diet_compatibility("veg", True, "veg")[0] is True
    assert check_diet_compatibility("egg", False, "veg")[0] is False
    assert check_diet_compatibility("nonveg", False, "veg")[0] is False
    assert check_diet_compatibility("veg", False, "jain")[0] is False
    assert check_diet_compatibility("veg", True, "jain")[0] is True
    assert check_diet_compatibility("veg", True, "jain", dish_name="Aloo Onion Paratha")[0] is False
    assert check_diet_compatibility("egg", False, "eggetarian")[0] is True
    assert check_diet_compatibility("nonveg", False, "eggetarian")[0] is False

    # 2. Turn-level safety tightening (e.g. nonveg profile asking for veg without dairy/peanuts)
    eff_diet, eff_al = extract_turn_safety_constraints(
        "order a vegetarian dinner without dairy, no peanuts",
        profile_diet="nonveg",
        profile_allergens=["shellfish"],
    )
    assert eff_diet == "veg"
    assert set(eff_al) == {"shellfish", "dairy", "peanut"}

    async with AsyncSessionLocal() as session:
        # 3. "Sweet House 27" in Delhi is a Chinese restaurant (R027) -> "Sweet" in restaurant proper name
        # MUST NOT trigger a Desserts-only filter!
        u_del = User(
            email=f"test_r27_{secrets.token_hex(4)}@twiggy.in",
            name="Test R27",
            password_hash="x",
            city="Delhi",
            address="CP, Delhi",
            lat=28.6225,
            lng=77.2146,
            diet="nonveg",
            allergens_json="[]",
            budget=500,
        )
        session.add(u_del)
        await session.commit()

        s_r27 = await search_restaurants_service(session, u_del, query="order from Sweet House 27")
        assert len(s_r27.restaurants) >= 1
        assert s_r27.restaurants[0].id == "R027"
        assert len(s_r27.restaurants[0].matching_safe_dishes) > 0

        # 4. "Spice Kitchen 79" in Bengaluru is a Desserts restaurant (R079) -> "Spice" in restaurant name
        # MUST NOT force min_spice>=3 and filter out 0-spice desserts!
        u_blr = User(
            email=f"test_r79_{secrets.token_hex(4)}@twiggy.in",
            name="Test R79",
            password_hash="x",
            city="Bengaluru",
            address="MG Road, Bengaluru",
            lat=12.9680,
            lng=77.5871,
            diet="veg",
            allergens_json="[]",
            budget=500,
        )
        session.add(u_blr)
        await session.commit()

        s_r79 = await search_restaurants_service(session, u_blr, query="order from Spice Kitchen 79")
        assert len(s_r79.restaurants) >= 1
        assert s_r79.restaurants[0].id == "R079"
        assert any(d.spice_level == 0 for d in s_r79.restaurants[0].matching_safe_dishes)

        # 5. Searching for dish "biryani" in Bengaluru MUST NOT match "Biryani Express 31" (R031, which only sells Desserts!)
        s_biryani = await search_restaurants_service(session, u_blr, query="biryani")
        returned_rids = {r.id for r in s_biryani.restaurants}
        assert "R031" not in returned_rids

        # 6. Verify compact structured payload for Muse Spark explicitly labels proper restaurant names & data notice
        llm_json = format_tool_payload_for_model("search_restaurants", s_r79.model_dump())
        assert "restaurant_proper_name" in llm_json
        assert "actual_cuisine" in llm_json
        assert "_data_notice" in llm_json

