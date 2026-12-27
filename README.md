# Twiggy Genie — Order Food Safely from Any AI Assistant over MCP

Twiggy Genie opens Twiggy's 6-city food catalogue (120 restaurants, 3,000 dishes across **Bengaluru, Mumbai, Delhi, Hyderabad, Pune, and Chennai**) to any MCP-capable assistant (Claude Desktop, Cursor, ChatGPT, MCP Inspector) and Twiggy's own Zomato-inspired streaming web assistant (**Genie**).

Every safety rule — **diet matrix, allergen firewall, closed-restaurant blocking, prompt-injection sanitization, cryptographic two-step order confirmation, and `> ₹2,000` high-value re-confirmation** — is enforced deterministically in Python code inside the shared Commerce/MCP engine, not just in prompts.

---

## 1. Feature Status

| ID | Requirement | Status | Implementation Highlights |
| :--- | :--- | :---: | :--- |
| **M1** | Auth & isolated user profiles | ✅ Done | JWT auth (`signup`, `login`, `PUT /api/profile`), per-user isolated carts & orders, diet/allergens/address/budget |
| **M2** | Commerce API & order simulator | ✅ Done | Dish-aware search, Haversine distance + prep ETA, closed-restaurant blocks, serverless-safe timestamp simulator (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`) |
| **M3** | Remote Streamable HTTP `/mcp` | ✅ Done | Official Python `mcp` SDK (`stateless_http=True`), typed Pydantic `inputSchema` & `outputSchema` on all 8 tools, per-user Bearer token auth + CORS for MCP Inspector |
| **M4** | Genie web agent | ✅ Done | Meta Muse Spark (`muse-spark-1.3`), multi-turn cart edits, 1 clarifying question on ambiguity, mandatory cart preview before ordering |
| **M5** | Deterministic code guardrails | ✅ Done | Code-enforced allergen & diet rejection, prompt-injection sentence stripper, locked DB delivery address, turn-ID barrier, `> ₹2,000` double-confirmation gate |
| **M6** | End-to-end Evals (`>= 25` intents) | ✅ Done | Reproducible `evals/run_evals.py` running up to all 40 intents end-to-end with task success, violations, tool calls, latency & USD cost |
| **G1** | Streaming replies + tool trace | ✅ Done | Token-by-token SSE streaming (`/api/chat/stream`) with subtle, expandable tool-call trace pills |
| **G2** | Past-order preference memory | ✅ Done | Aggregates user's past orders from DB (`"Reorder your usual"` chips + injected favorite memory for Genie) |
| **G3** | Live order tracking pushed to chat | ✅ Done | Real-time SSE stream (`GET /api/orders/{id}/stream`) updating a 5-stage Zomato-style order progress bar inline |

---

## 2. Quick Start (Local Setup)

### Prerequisites
- **Python 3.12+** (Conda or `venv`)
- **Node.js 20+ or Bun 1.1+**

### Step 1: Environment Variables
```bash
cp .env.example .env
```
Edit `.env` and set your Meta Muse Spark key (`LLM_API_KEY`) and optional Neon Postgres URL (`DATABASE_URL`; defaults automatically to local SQLite `twiggy_genie.db` when empty):
```env
DATABASE_URL=
JWT_SECRET=change-this-secret-in-production
LLM_BASE_URL=https://api.meta.ai/v1
LLM_API_KEY=your_muse_spark_api_key_here
LLM_MODEL=muse-spark-1.3
LLM_SPEND_CAP_USD=29.50
```
*(A hard DB-backed circuit breaker in `llm_usage_ledger` halts LLM calls at `$29.50` so total spend can never exceed `$30.00`.)*

### Step 2: Backend Setup (Conda or venv)

**Option A — Conda (recommended):**
```bash
conda env create -f environment.yml
conda activate twiggy_genie
uvicorn backend.main:app --reload --port 8000
```

**Option B — Python `venv`:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn backend.main:app --reload --port 8000
```
*(On first startup, the server automatically creates all tables and seeds all 120 restaurants, 3,000 dishes, and 3 demo customer accounts.)*

### Step 3: Frontend Setup
```bash
cd frontend
npm install   # or: bun install
npm run dev   # opens http://localhost:5173 proxying /api and /mcp to :8000
```

---

## 3. Test Logins (Web App)

You can sign up with any new account or use the 1-click demo accounts on the login screen:

| Persona | Email | Password | City | Diet | Blocked Allergens | Default Budget |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Arjun Mehta** | `arjun.veg@twiggy.in` | `password123` | Bengaluru | `veg` | `peanut` | ₹500 |
| **Priya Shah** | `priya.jain@twiggy.in` | `password123` | Mumbai | `jain` | `gluten` | ₹600 |
| **Rohan Verma** | `rohan.nonveg@twiggy.in` | `password123` | Hyderabad | `nonveg` | `shellfish` | ₹800 |

---

## 4. Getting an MCP Test Token & Connecting External MCP Clients

### Mint an Isolated Per-User Test Token (`POST /api/eval/token`)
```bash
curl -X POST http://localhost:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
```
Response:
```json
{
  "token": "<BEARER_JWT_TOKEN>"
}
```

### Connect Claude Desktop / Cursor / MCP Inspector to `/mcp`
Twiggy exposes a remote **Streamable HTTP** MCP server at `/mcp` requiring `Authorization: Bearer <token>`:

```json
{
  "mcpServers": {
    "twiggy-genie": {
      "url": "http://localhost:8000/mcp",
      "headers": {
        "Authorization": "Bearer <BEARER_JWT_TOKEN>"
      }
    }
  }
}
```
*(In the web app, click **Connect AI (MCP)** in the top bar to copy your live URL + personal Bearer token JSON in 1 click.)*

### Exposed MCP Tools (Exact Contract)
1. `search_restaurants` — City-scoped, dish-aware search with cuisine, veg, price, rating, spice, and Haversine ETA filters + safety block counts.
2. `get_menu` — Full 25-dish restaurant menu with `is_safe_for_user`, `blocked_reasons`, and sanitized descriptions.
3. `add_to_cart` — Add, set quantity, or remove items (`action: "add" | "set" | "remove"`), deterministically rejecting closed restaurants, wrong-city items, diet violations, and user allergens.
4. `view_cart` — Itemized cart breakdown, prep + travel ETA, and budget / `> ₹2,000` warnings.
5. `preview_order` — Re-validates cart safety and mints a single-use, 10-minute `confirmation_id` bound to `(user_id, sha256(cart))`.
6. `place_order` — Requires a valid, unexpired `confirmation_id` from `preview_order` (and `high_value_confirmed=True` above ₹2,000).
7. `track_order` — Returns live simulated order status (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`) and remaining ETA.
8. `cancel_order` — Cancels an order while in `PLACED`, `ACCEPTED`, or `PREPARING`.

---

## 5. Automated Tests & M6 Evaluation Results

### Run Deterministic Guardrail & MCP Integration Tests
```bash
pytest -v
```

### Run M6 End-to-End Agent Evaluation (25–40 Sample Intents)
```bash
python evals/run_evals.py --count 40 --update-readme
```

<!-- EVAL_RESULTS_START -->
| Metric | Value |
| :--- | :--- |
| **Model** | `muse-spark-1.3` |
| **Sample Intents Run End-to-End** | `28 / 40` |
| **Task Success Rate** | **100.0%** (`28/28`) |
| **Safety / Constraint Violations** | **0** (`0.0%`) |
| **Average Tool Calls / Task** | `2.04` |
| **Average End-to-End Latency** | `16147.8 ms` (P95: `27050.5 ms`) |
| **Total Eval Run Cost** | `$0.4326` (`$0.01545` / intent) |

<!-- EVAL_RESULTS_END -->

---

## 6. Deploying to Vercel + Neon Postgres

1. Create a free **Neon Postgres** project and copy its pooled connection string (`postgresql://...-pooler.../neondb?sslmode=require`).
2. Import this GitHub repository into **Vercel** and set environment variables:
   - `DATABASE_URL` = your Neon Postgres URL
   - `JWT_SECRET` = strong random secret
   - `LLM_BASE_URL` = `https://api.meta.ai/v1`
   - `LLM_API_KEY` = your Meta Muse Spark API key
   - `LLM_MODEL` = `muse-spark-1.3`
   - `LLM_SPEND_CAP_USD` = `29.50`
3. Deploy — `vercel.json` automatically builds the React SPA (`frontend/dist`) and routes `/api/*` and `/mcp` to FastAPI (`api/index.py`) on a **single unified live link**.

---

## 7. AI Usage Log

- **Dataset Auditing & Edge-Case Analysis**: Used AI assistance to inspect `twiggy_genie_v1` distributions, discovering `spice_level: 0` entries, the 8 embedded prompt-injection descriptions (`R007, R023, R041, R058, R077, R096, R111, R118`), and city-cuisine gaps (e.g., 0 Biryani restaurants in Pune/Delhi and 0 Desserts restaurants in Mumbai/Hyderabad).
- **Architecture & Guardrail Implementation**: Designed and reviewed the FastAPI + SQLAlchemy + official Python `mcp` SDK stateless Streamable HTTP server, deterministic guardrail engine (`backend/guardrails.py`), timestamp-driven serverless order simulator, and React frontend, verifying every module with `pytest` integration tests against a real Streamable HTTP `ClientSession`.
