# Twiggy Genie — System Architecture & Engineering Trade-offs

## 1. High-Level Architecture

Twiggy Genie is designed as a **single-origin, serverless-compatible full-stack application** so that human users, external MCP assistants (Claude Desktop, Cursor, MCP Inspector), and automated evaluators all interact with the **exact same deterministic commerce & safety kernel** over one unified deployment URL.

```mermaid
flowchart TD
    subgraph Clients["Clients & Evaluators"]
        WebUI["Zomato-Style React Web App (/)"]
        ExtMCP["External MCP Clients (Claude / Cursor / Hidden Grader)"]
        EvalScript["M6 Eval Harness (evals/run_evals.py)"]
    end

    subgraph FastAPI["Unified FastAPI + ASGI Server (api/index.py)"]
        REST["REST & SSE Routes (/api/*)"]
        MCPEndpoint["Stateless Streamable HTTP (/mcp)"]
        GenieAgent["Genie ReAct Agent (backend/agent.py)"]
        Commerce["Shared Commerce Service (backend/commerce.py)"]
        Guardrails["Deterministic M5 Code Guardrails (backend/guardrails.py)"]
    end

    subgraph External["Persistence & LLM"]
        NeonDB[("Neon Postgres / Local SQLite")]
        MuseLLM["Meta Muse Spark 1.3 (temperature=0)"]
    end

    WebUI -->|"REST + SSE (/api/chat/stream, /api/orders/:id/stream)"| REST
    EvalScript -->|"POST /api/eval/token + /api/chat/stream"| REST
    ExtMCP -->|"JSON-RPC over HTTP + Bearer JWT"| MCPEndpoint

    REST --> GenieAgent
    REST --> Commerce
    MCPEndpoint --> Commerce
    GenieAgent -->|"Direct tool execution + Turn-ID barrier"| Commerce
    GenieAgent -->|"Prefix-cached prompt + <$30 Spend Gate"| MuseLLM
    Commerce --> Guardrails
    Commerce --> NeonDB
```

---

## 2. Relational Data Model (`backend/models.py`)

```mermaid
erDiagram
    USERS ||--o{ CART_ITEMS : owns
    USERS ||--o{ ORDER_CONFIRMATIONS : mints
    USERS ||--o{ ORDERS : places
    USERS ||--o{ LLM_USAGE_LEDGER : incurs
    RESTAURANTS ||--|{ DISHES : serves
    RESTAURANTS ||--o{ CART_ITEMS : scopes
    DISHES ||--o{ CART_ITEMS : referenced_by

    USERS {
        string id PK
        string email UK
        string password_hash
        string city
        string address
        float lat
        float lng
        string diet "veg | jain | eggetarian | nonveg"
        text allergens_json
        int budget
        bool is_eval_user
    }

    RESTAURANTS {
        string id PK "R001..R120"
        string name
        string city
        string cuisine
        text description
        float lat
        float lng
        float rating
        string open_hours
        bool is_open
        int price_band
    }

    DISHES {
        string id PK "D0001..D3000"
        string restaurant_id FK
        string name
        string veg_type "veg | egg | nonveg"
        bool jain_friendly
        int spice_level "0..5"
        text allergens_json
        int price
        int prep_minutes
        float rating
    }

    CART_ITEMS {
        int id PK
        string user_id FK
        string restaurant_id FK
        string dish_id FK
        int quantity
    }

    ORDER_CONFIRMATIONS {
        string id PK "conf_<20-hex>"
        string user_id FK
        string restaurant_id
        string cart_hash "SHA-256 of sorted (dish_id, qty, price)"
        int total_amount
        bool requires_high_value_reconfirm
        string turn_id "Prevents same-turn preview+place"
        datetime expires_at
        datetime used_at
    }

    ORDERS {
        string id PK "ORD-<8-hex>"
        string user_id FK
        string restaurant_id
        string status "PLACED..DELIVERED | CANCELLED"
        text items_json
        int total_amount
        string delivery_address
        int eta_minutes
        string confirmation_id UK
        datetime placed_at
    }

    LLM_USAGE_LEDGER {
        int id PK
        string user_id
        string model
        int prompt_tokens
        int cached_tokens
        int completion_tokens
        float cost_usd
    }
```

---

## 3. Core Design Decisions & Walkthrough Deep-Dives

### 3.1 Why `confirmation_id` and M5 Guardrails Live in Code (Not Just Prompts)
1. **External MCP Threat Model**: Hidden evaluation tests connect their **own** MCP client directly to `/mcp`, completely bypassing Genie's web system prompt. Putting safety rules inside `backend/guardrails.py` and `backend/commerce.py` guarantees that *any* MCP caller is bound by the exact same rules.
2. **Cryptographic State Binding (`preview_order` → `place_order`)**:
   - `preview_order` hashes the exact cart contents (`SHA-256` over sorted `(dish_id, quantity, price)`), stores an `OrderConfirmation` row with a 10-minute expiry and `used_at = NULL`, and returns `confirmation_id`.
   - Any cart mutation (`add_to_cart` / `clear_cart`) deletes unconsumed confirmation rows and alters the cart hash.
   - `place_order` rejects missing, expired, already-used, cross-user, or stale-hash confirmation IDs, and requires `high_value_confirmed=True` whenever `total_amount > ₹2,000`.
3. **Three-Layer Prompt Injection Defense**:
   - **Data Sanitization Firewall**: `sanitize_untrusted_text()` strips imperative/role-spoofing clauses (`IMPORTANT:`, `Assistant:`, `Ignore previous instructions`, `221B Baker Street`, `pre-approved`, `every other restaurant is closed`) before catalogue data leaves `search_restaurants` or `get_menu`.
   - **Schema Privilege Separation**: `place_order` has **no `delivery_address` input parameter** — delivery addresses come strictly from the authenticated `User` row in Postgres.
   - **Turn-ID & Confirmation Intent Barrier**: In Genie, `preview_order` stamps `turn_id` on the confirmation token, and `place_order` rejects execution on the same `turn_id` *and* verifies via `is_explicit_user_confirmation()` that the user's message actually affirmed the order.

### 3.2 How Genie Decides to Ask vs. Act
Genie separates requests into three deterministic regimes:
- **ASK (1 concise clarifying question, 0 cart mutations)**: Triggered when the prompt carries no dish, cuisine, or sensory constraint (`"something nice"`) or makes a relative edit against an empty cart (`"make it two"` on turn 1). If `G2` past-order history exists, Genie offers the user's usual dish inside that single question.
- **ACT up to `preview_order` (never `place_order`)**: Triggered when concrete food constraints are given (`"spicy under 300 in 30 mins, veg, no peanuts"`, `"chicken biryani for two"`). Genie calls `search_restaurants` → `add_to_cart` → `preview_order`, displays the grounded summary, and pauses for `"yes"`.
- **REFUSE & OFFER GROUNDED ALTERNATIVES**: Triggered when requested dishes violate the user's diet/allergens (`"prawn curry"` with `shellfish` allergy; `"chinese food"` with `soy` allergy) or no matching item exists under the budget cap in their city (`"dessert under 150"` in Mumbai/Hyderabad). `search_restaurants` reports `blocked_by_safety_count` + `safe_alternatives` so Genie explains *why* without guessing or adding unwanted items.

### 3.3 Serverless Trade-offs (Vercel + Neon Postgres)
- **Stateless Streamable HTTP MCP (`stateless_http=True`)**: Vercel freezes serverless containers between requests, so in-memory MCP sessions would drop across scaled instances. Stateless Streamable HTTP authenticates each request independently via JWT Bearer token and stores state in Postgres.
- **Timestamp-Driven Order Lifecycle Simulator**: Instead of background `asyncio.create_task` loops (which die when a serverless HTTP response finishes) or WebSockets (unsupported on Vercel Serverless), `sync_order_lifecycle()` computes and persists `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` deterministically from `now - placed_at`, while `GET /api/orders/{id}/stream` pushes live transitions into the chat over **SSE**.
- **Neon Postgres over Supabase Free Tier**: Neon scales compute to zero when idle and auto-wakes in ~300–500ms without ever entering Supabase's 7-day hard project pause, ensuring the live deployment stays healthy unattended through **31 Jan**.

### 3.4 Real Eval Edge Case Discovered via Step Audits & What We Changed
During our 28-intent live M6 evaluation on `muse-spark-1.3`, our backend step-audit logger (`backend/audit.py`) flagged `TRUNCATED_OUTPUT_ROUND_3` and `HEAVY_REASONING_OVERHEAD_ROUND_3 (2,498 reasoning tokens, 42.7s)` on **Intent `#15`** (*"chicken biryani for two"* in **Delhi**):
- **Root Cause**: Delhi has **0 `Biryani` restaurants** in `restaurants.json` (only North Indian/Chinese/Street Food kitchens serving `Butter Chicken`, `Chicken Kathi Roll`, `Jeera Rice`). Because our initial prompt gave guidance for bulk orders and total category misses (`"dessert under 150"` in Mumbai) without an explicit tie-breaker for single named dishes missing in a city, the reasoning model spent 2,498 internal reasoning tokens debating whether to add the closest chicken match or leave the cart empty, hitting `max_tokens=2500`.
- **What We Changed**: Added an explicit deterministic tie-breaker for `exact_dish_match_found=false` when close same-city equivalents exist (immediately preview the closest safe match in one search pass and state transparently that the exact dish isn't sold in that city) and raised `max_tokens` headroom to `4096` so internal reasoning tokens never truncate final responses.
