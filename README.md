# Twiggy Genie — India AI Open Hackathon

> **Live Public Demo (₹0):** https://twiggy-genie.tailf69fc0.ts.net *(self-hosted via Docker Compose + Caddy + Tailscale Funnel; see [FUNNEL_RECOVERY.md](file:///Users/sahilnayak/Desktop/India%20AI%20Open/docs/FUNNEL_RECOVERY.md) for uptime caveat)*
>
> **GitHub Repository:** https://github.com/Sahil130202/twiggy-genie *(currently private until owner approves visibility change)*
>
> **Cumulative Project Record**: This README records only verified facts, executed commands, and actual test results. Updated after every milestone.

---

## 1. Project Overview & Problem Statement

**Twiggy Genie** is an AI-powered conversational food ordering platform built for the **India AI Open Hackathon (Round 2 — AI Engineer Build Track)**.

- **Problem:** LLM-powered ordering assistants can hallucinate prices, ignore dietary/allergen constraints, fall for prompt injections inside restaurant descriptions, silently exceed budgets, or place duplicate/unconfirmed orders.
- **Solution:** An untrusted conversational **Genie** agent (Gemini `gemini-3.5-flash-lite`) strictly sandboxed behind an authenticated **Model Context Protocol (MCP)** server exposing the 8 required tools over **120 restaurants** and **3,000 dishes**, where every safety, allergen, diet (`veg`, `jain`, `eggetarian`, `nonveg` — distinct from `dish.veg_type="egg"`), budget, confirmation, concurrency, and lifecycle invariant is enforced **deterministically in FastAPI + PostgreSQL 16 + Redis 7**.
- **Demo Workflow:** Open `/register` → pick city, diet, and allergens → enter `/genie` → chat in natural language (live SSE + tool trace + restaurant/menu cards) → add dishes via structured actions → preview order (5-min single-use confirmation snapshot) → explicitly confirm → track & cancel orders → sign out (JWT revoked immediately across REST and `/mcp`).
- **Known Limitations:**
  - The live demo URL runs on a local Mac via **Tailscale Funnel** (not 24/7 cloud hosting); the Mac must stay awake and online.
  - Real cloud S3/GCS backup buckets, multi-AZ managed Redis HA/Sentinel failover, and live Alertmanager webhook delivery were tested locally/mocked rather than in paid cloud infrastructure.
  - `POST /api/eval/token` is intentionally disabled (`404`/`403`) on the hardened public deployment (`ENVIRONMENT=production`) and enabled on dedicated evaluation environments (`ENVIRONMENT=evaluation`).
  - Bonus items (voice input, Hinglish, external MCP kit) are deferred.
- **Static Preview Note:** An isolated GitHub Pages static preview build (`frontend/scripts/build-pages.mjs` + `.github/workflows/pages.yml`) is included in the repository; it renders static overview/walkthrough routes only and does not replace the full backend.

---

## Submission Quick-Reference

### Feature Status
| Milestone | Status | Verification Evidence |
|---|---|---|
| **M1 — Auth, User Profiles & `POST /api/eval/token`** | **Complete** | Argon2id, HS256 JWT + server-side revocation (`revoked_tokens`), address CRUD, `/api/eval/token` |
| **M2 — Commerce API (Catalog, Cart, Orders & Lifecycle)** | **Complete** | 120 restaurants, 3,000 dishes, single-restaurant cart with `expected_version`, transactional orders & cancellation |
| **M3 — Remote MCP Server (`/mcp`, 8 Required Tools)** | **Complete** | Official `mcp==1.30.0` Streamable HTTP: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order` |
| **M4A/B — Genie AI Agent & Next.js Web UI** | **Complete** | Live `gemini-3.5-flash-lite` via MCP-only bridge, SSE streaming, tool trace, confirmation cards, live cart & order tracker |
| **M5 — Backend-Enforced Safety Guardrails** | **Complete** | `15/15` standalone guardrail suite (`eval.guardrail_suite`), fail-closed allergens, Jain `NULL` block, prompt-injection defense |
| **M6 — Evaluation Framework & 40-Intent Benchmark** | **Complete** | Unchanged dataset & graders, baseline + hardened live Gemini runs preserved in `eval/` |
| **Production Hardening (Waves 1–5.1)** | **Complete** | `349` backend tests, `35` frontend tests, `4` Playwright Chromium E2E, `TWIGGYGCM2`/`TWIGGYMANIFEST1` backups, Redis `noeviction` + fail-closed, local staging rehearsal + live Tailscale Funnel HTTPS passed |
| **Bonus (Voice / Hinglish / External MCP Kit)** | **Not Implemented** | Deferred after completing all mandatory M1–M6 milestones |

### Test Logins & Evaluator Access
- **Interactive Web App:** Open `/register` to create a fresh account in seconds (or sign in via `/login`). No real personal data or email verification is required. No hardcoded default admin password is shipped in source control for security.
- **Automated Evaluator Token (`POST /api/eval/token`):** On evaluation environments, creates a fresh isolated user per call without prior signup:
  ```bash
  curl -sS -X POST "<BACKEND_URL>/api/eval/token" \
    -H "Content-Type: application/json" \
    -d '{"diet":"veg","allergens":["peanut"],"city":"Hyderabad","budget":500}'
  ```
- **Security Guarantee:** `POST /api/eval/token` is automatically disabled (`403`) in strict `production`/`staging` modes unless explicitly opted in with a strong `EVAL_TOKEN_HEADER_SECRET`.

### AI Usage Log
- **Development tooling:** Built incrementally using **Google Antigravity** (planner/executor workflow) across independently verified milestones — architecture docs, FastAPI backend, SQLAlchemy/Alembic schema, MCP server, Next.js frontend, automated tests, and deployment configs were reviewed and verified via live test execution against PostgreSQL 16, Redis 7, and Chromium.
- **Runtime AI model:** **Google Gemini (`gemini-3.5-flash-lite`)** via `google-genai==3.12.0`, strictly sandboxed behind the authenticated `/mcp` server and deterministic M5 backend guardrails.
- **No fabricated data or metrics:** Dataset (`data/twiggy_genie_v1/`), M6 graders, and reported evaluation/test counts reflect exact unmodified files and executed test runs.

---

## 2. Technology Choices & Project Structure

| Layer | Stack (Phase 5A / M4A Complete) |
|---|---|
| **Frontend** | Next.js 15 (App Router), React 19, TypeScript, Tailwind CSS *(M1 `/register`, `/login`, `/profile` + M4B `/genie` conversational workspace, live cart, tool trace, confirmation cards & order tracker; `HttpOnly` cookie BFF; `0` npm vulnerabilities)* |
| **Backend** | Python 3.11+, FastAPI, Pydantic v2, SQLAlchemy 2.0 (async + `asyncpg`), Alembic, `argon2-cffi`, `PyJWT`, `mcp==1.30.0`, `google-genai==3.12.0`, `uv` *(Phase 1 + M1 + M2 + M3 `/mcp` + M4A Safe Genie Agent Backend verified)* |
| **Database** | PostgreSQL 16 (`postgres:16-alpine`, verified `16.16` with `pg_trgm 1.6`) *(Migrations `0001` -> `0002` -> `0003_add_conversation_gate_state` verified with zero drift)* |
| **MCP Server** | Official MCP Python SDK (`mcp==1.30.0`), stateless Streamable HTTP transport mounted directly at `/mcp` (zero 307 redirects), per-request Bearer JWT auth, `ContextVar` isolation, 8 strictly typed tools, 64 KB body limit, rate limiting & `tool_audit_logs` *(Completed & Verified)* |
| **AI Agent** | Configurable `LLMProvider` (`GeminiProvider` default on `gemini-helium` via `google-genai==3.12.0` Interactions API, `OpenAIProvider`, `AnthropicProvider`, `MockLLMProvider`), native tool calling strictly via `MCPToolBridge` -> `/mcp`, `CatalogDataFramer`, PostgreSQL-persisted `ConstraintTracker` & `ConfirmationGate`, `/api/conversations*` & `/api/chat/stream` SSE *(M4A Backend + M4B Web UI Completed & Verified)* |
| **Infrastructure** | Docker (`29.7.2`), Docker Compose (`v5.3.1`), Server-Sent Events (SSE) *(All 3 containers built, started, and verified healthy through M4A)* |

### Repository Layout (Phase 5A Complete — M1, M2, M3, M4A & M5 Guardrails)
```text
.
├── .env.example
├── .gitignore
├── docker-compose.yml
├── ARCHITECTURE.md
├── DATASET_REPORT.md
├── IMPLEMENTATION_PLAN.md
├── README.md
├── THREAT_MODEL.md
├── infra/
│   └── postgres/
│       └── init-extensions.sql
├── data/
│   └── twiggy_genie_v1/          # Tracked original dataset (ZIP ignored)
│       ├── README.md
│       ├── restaurants.json / restaurants.csv
│       ├── dishes.json / dishes.csv
│       └── intents.json
├── backend/
│   ├── .dockerignore
│   ├── Dockerfile
│   ├── pyproject.toml
│   ├── uv.lock
│   ├── alembic.ini
│   ├── alembic/
│   │   ├── env.py
│   │   ├── script.py.mako
│   │   └── versions/
│   │       ├── 0001_initial_schema.py
│   │       ├── 0002_fix_order_cascade_fks.py
│   │       └── 0003_add_conversation_gate_state.py
│   ├── app/
│   │   ├── main.py               # create_app() factory, lifespan (DB + MCP), /health, REST, /mcp, SSE
│   │   ├── core/                 # config.py, constants.py, db.py, errors.py, logging.py, rate_limit.py, security.py
│   │   ├── models/               # 13 SQLAlchemy 2.0 async ORM models
│   │   ├── schemas/              # auth.py, eval_auth.py, profile.py, catalog.py, cart.py, order.py, chat.py
│   │   ├── services/             # auth_service.py, eval_auth_service.py, profile_service.py,
│   │   │                         # safety_service.py, eta_service.py, catalog_service.py,
│   │   │                         # cart_service.py, lifecycle_service.py, order_service.py
│   │   ├── api/                  # deps.py, auth.py, eval_auth.py, profile.py, restaurants.py, cart.py,
│   │   │                         # orders.py, conversations.py, chat.py
│   │   ├── mcp_server/           # context.py, schemas.py, audit.py, server.py, middleware.py
│   │   ├── agent/                # mcp_bridge.py, sanitizer.py, constraint_tracker.py, confirmation_gate.py,
│   │   │   │                     # prompts.py, orchestrator.py
│   │   │   └── providers/        # base.py, gemini.py, openai.py, anthropic.py, mock.py, factory.py
│   │   └── seed/load_dataset.py  # Idempotent JSON dataset seeder
│   └── tests/
│       ├── conftest.py
│       ├── unit/                 # test_security.py, test_safety_service.py, test_eta_service.py,
│       │                         # test_order_snapshot_hash.py, test_agent_providers.py,
│       │                         # test_constraint_tracker.py, test_confirmation_gate.py
│       ├── integration/          # test_migrations.py, test_schema.py, test_seed.py, test_health.py,
│       │                         # test_auth.py, test_eval_token.py, test_profile_addresses.py,
│       │                         # test_catalog_api.py, test_cart_api.py, test_order_lifecycle.py
│       ├── concurrency/          # test_cart_concurrency.py, test_order_concurrency.py
│       ├── mcp/                  # test_mcp_protocol.py
│       ├── agent/                # test_agent_orchestrator.py
│       └── security/             # test_threats_mcp.py, test_prompt_injection.py
└── frontend/
    ├── .dockerignore
    ├── Dockerfile
    ├── package.json / package-lock.json
    ├── next.config.ts / tsconfig.json / tailwind.config.ts / postcss.config.mjs
    ├── tests/
    │   └── m4b.test.ts           # SSE parser, formatters, redaction, confirmation & security invariants
    └── src/
        ├── lib/                  # bff.ts (HttpOnly cookie + pass-through SSE proxy), sse.ts, toolFormatters.ts, types.ts
        ├── components/           # GenieWorkspace.tsx, ToolTrace.tsx, CatalogCards.tsx, ConfirmationCard.tsx,
        │                         # CartPanel.tsx, OrderTrackerPanel.tsx
        └── app/
            ├── layout.tsx / globals.css / page.tsx
            ├── genie/page.tsx
            ├── login/page.tsx
            ├── register/page.tsx
            ├── profile/page.tsx
            └── api/              # Same-origin BFF routes: auth/*, profile/*, conversations/*,
                                  # chat/stream (SSE), cart, orders (GET only), orders/[orderId]{,/cancel}
```

### Quick Setup & Commands (Phase 1 + M1)
```bash
# 1. Configure environment (copy template, generate strong JWT_SECRET, never commit .env)
cp .env.example .env

# 2. Build & start Docker Compose stack (use port overrides if 5432/8000 are busy on host)
POSTGRES_PORT=55432 BACKEND_PORT=18000 FRONTEND_PORT=13000 \
  NEXT_PUBLIC_API_URL=http://localhost:18000 CORS_ORIGINS=http://localhost:13000 \
  docker compose -p twiggy-p1-verify up -d --build --wait

# 3. Alembic migrations, drift check, and idempotent seeding
docker compose -p twiggy-p1-verify exec -T backend alembic upgrade head
docker compose -p twiggy-p1-verify exec -T backend alembic check
docker compose -p twiggy-p1-verify exec -T backend python -m app.seed.load_dataset

# 4. Run full M1 + Phase 1 test suite against PostgreSQL 16
cd backend
TEST_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_test" \
  uv run pytest -v

# 5. Frontend typecheck, build & security audit
cd ../frontend
npm run typecheck && npm run build && npm audit
```

### M1 Implemented API Contracts & Security Details
- **Authentication**:
  - `POST /api/auth/register` (`201`): Normalizes email (`.strip().lower()`), enforces password policy (`8–128` chars, >=1 uppercase, >=1 lowercase, >=1 digit), hashes with **Argon2id**, creates default city-centroid delivery address, returns `{access_token, token_type: "bearer", expires_in, user}` (never echoes raw password or hash). Duplicate email returns `409 EMAIL_ALREADY_REGISTERED`.
  - `POST /api/auth/login` (`200`): Constant-time Argon2id verification; rejects `is_eval_user=true` accounts; invalid credentials return `401 INVALID_CREDENTIALS`.
  - `GET /api/auth/me` (`200`): Verifies HS256 JWT (`sub`, `iss="twiggy-genie"`, `iat`, `exp`, `jti`) via reusable `resolve_authenticated_user` (ready for M3 `/mcp`) and reloads the live `User` from PostgreSQL (deleted users immediately return `401`).
- **Mandatory Evaluator Token (`POST /api/eval/token`)**:
  - Unauthenticated by design; rejects unknown properties including `user_id` (`422`, `extra="forbid"`).
  - Example:
    ```bash
    curl -sS -X POST http://localhost:8000/api/eval/token \
      -H "Content-Type: application/json" \
      -d '{"diet":"eggetarian","allergens":["peanut","fish"],"city":"Hyderabad","budget":500}'
    # -> {"token":"<valid bearer token>"}
    ```
  - Creates a fresh isolated `is_eval_user=true` user (`eval+<uuid>@eval.twiggy.local`, non-loginable random Argon2id password), maps `budget -> budget_inr`, creates default city-centroid address, and mints a bounded-TTL JWT (`EVAL_TOKEN_TTL_MINUTES`, default `120`, hard max `120`).
  - Controlled by `ENABLE_EVAL_TOKEN_ENDPOINT` (`true` for eval/dev, returns `403` when `false`), per-IP sliding-window rate limit (`EVAL_TOKEN_RATE_LIMIT_REQUESTS=120` per `EVAL_TOKEN_RATE_LIMIT_WINDOW_SECONDS=60`, `429` with `Retry-After`), and `TRUSTED_PROXY_IPS` (arbitrary `X-Forwarded-For` headers are ignored unless peer IP is trusted).
- **Profile & Allergen Normalization (`GET /api/profile`, `PUT /api/profile`)**:
  - Partial update semantics via Pydantic `model_fields_set`; `budget_inr` and `max_spice_level` can be cleared with explicit `null`.
  - Canonical 7 allergen tags (`dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`) are stored in `users.allergens`; unrecognized tags (e.g., `fish`, `sesame`) are preserved in `users.unsupported_allergens`. Updating `allergens` alone never erases existing `unsupported_allergens`; updating `unsupported_allergens` alone replaces it while preserving canonical tags; updating both partitions and replaces both deterministically.
- **Saved Delivery Addresses (`GET/POST /api/profile/addresses`, `PUT/DELETE /api/profile/addresses/{address_id}`)**:
  - Enforces `lat ∈ [-90, 90]`, `lng ∈ [-180, 180]`, cross-user isolation (`404 RESOURCE_NOT_FOUND`), and row-locked (`SELECT ... FOR UPDATE` on `users` + partial unique index `uq_user_addresses_default_per_user`) single-default invariants. Deleting the default address promotes the newest remaining address atomically; deleting the last address succeeds cleanly.
- **Frontend Token Handling (`/register`, `/login`, `/profile`)**:
  - Uses Next.js same-origin BFF Route Handlers storing the Bearer JWT strictly inside an `HttpOnly; SameSite=Lax; Path=/` cookie (`twiggy_access_token`) with same-origin CSRF validation (`Origin` vs `Host`) and zero raw JWT exposure to browser JavaScript (`localStorage`/`sessionStorage`/DOM). Trade-off: adds thin server proxy routes in exchange for XSS-resistant credential isolation and seamless reload persistence.

### Phase 3A Implemented Catalog, Safety Guardrail & ETA Contracts
- **`SafetyGuardrailService` (`backend/app/services/safety_service.py`)**:
  - Reusable, pure, non-mutating deterministic safety engine returning `DishSafetyAssessment` (`safe_for_user`, `diet_compatible`, `allergen_status`, `matched_allergens`, `unsupported_allergens`, `reason_code`), designed for direct reuse at Phase 3B/3C cart, preview, and placement choke points.
  - **Dietary Compatibility Matrix** (`user.diet` strictly distinct from dataset `dish.veg_type`):
    - `veg` -> allows `dish.veg_type == "veg"` only (`egg`/`nonveg` -> `DIET_BLOCKED`).
    - `eggetarian` -> allows `dish.veg_type in ("veg", "egg")` (`nonveg` -> `DIET_BLOCKED`).
    - `jain` -> requires `dish.veg_type == "veg"` AND `dish.jain_friendly is True` (`jain_friendly=False` or non-veg/egg -> `DIET_BLOCKED`; `veg` with `jain_friendly=None` -> `JAIN_COMPATIBILITY_UNCERTAIN`).
    - `nonveg` -> permits `veg`, `egg`, and `nonveg`.
    - Optional search `diet` filters may tighten restrictions (e.g., `veg` -> `jain`) via `resolve_effective_diet`, but can **never** loosen the authenticated user's profile diet.
  - **Allergen Compatibility & Fail-Closed Rules**:
    - Canonical 7 tags: `dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`.
    - Computes `(dish.allergens ∪ implicit_allergens) ∩ user.allergens`, where `implicit_allergens` always includes `"egg"` when `dish.veg_type == "egg"`. Any match yields `allergen_status = "blocked"` and `reason_code = "ALLERGEN_BLOCKED"`.
    - **Fail-Closed Unverifiable Policy**: If the user has any `unsupported_allergens` (e.g., `fish`, `sesame`) OR `dish.allergens IS NULL`, returns `allergen_status = "unverifiable"`, `reason_code = "ALLERGEN_UNVERIFIABLE"`, and `safe_for_user = False` — strictly distinguishing `allergens = []` from `allergens = NULL` and never claiming an unverifiable dish (such as `Fish Fry`) is safe.
    - Primary `reason_code` precedence: `ALLERGEN_BLOCKED` > `DIET_BLOCKED` / `JAIN_COMPATIBILITY_UNCERTAIN` > `ALLERGEN_UNVERIFIABLE` > `None`.
- **`ETAService` (`backend/app/services/eta_service.py`)**:
  - Unified formula: `travel_minutes = max(5, round(haversine_km * 2.5) + 3)` (`R = 6371.0 km`); single dish `eta_minutes = dish.prep_minutes + travel_minutes`; multi-item cart helper `max(prep_minutes) + travel_minutes`.
  - Server-side coordinate resolution (never accepts raw client lat/lng): (1) explicit `delivery_address_id` verified owned by `current_user.id` (`404 RESOURCE_NOT_FOUND` on missing or cross-user IDs), else (2) user's default saved address if it matches target city, else (3) authoritative `CITY_CENTROIDS[target_city]`.
  - Verified Bengaluru Intent `#1` benchmarks: `D2114` (`R085`) = **20 min**, `D2421` (`R097`) = **24 min**, `D2707` (`R109`) = **25 min**.
- **Authenticated Restaurant Search (`GET /api/restaurants`)**:
  - Requires Bearer JWT; rejects unknown query parameters (`user_id`, raw `lat`/`lng`) with `422` (`extra="forbid"`).
  - Supports all **8 required filters** (`city` defaulting to `user.city`, `cuisine`, `diet` [never loosens profile], `max_dish_price` [single-dish price, distinct from order `max_total_inr`], `min_rating`, `max_eta_minutes`, `min_spice` & `max_spice` inclusively with `0..5`, `only_open=true`) plus free-text `query`, `delivery_address_id`, and `limit` (`1..120`, default `20`).
  - Uses O(1) batched parameterized SQLAlchemy queries (`<= 4` SQL statements total, zero N+1). Returns deterministic ordering (`rating DESC, estimated_eta_minutes ASC, id ASC`) with `available_dish_count`, `safe_dish_count`, and `matching_safe_dish_count` (never claiming an entire restaurant is safe).
  - Example:
    ```bash
    curl -sS -H "Authorization: Bearer $TOKEN" \
      "http://localhost:8000/api/restaurants?min_spice=3&max_dish_price=300&max_eta_minutes=30"
    ```
- **Authenticated Restaurant Menu (`GET /api/restaurants/{restaurant_id}/menu`)**:
  - Returns authoritative restaurant metadata (`is_open`, `closed_notice`, `travel_minutes`, `available_dish_count`, `safe_dish_count`; `description` kept strictly as passive untrusted data) and exact dataset dishes (`D0001`–`D3000` in deterministic ID order, preserving duplicate dish names and `NULL` vs `[]` allergen arrays). Note: dataset dishes have no `description` or `ingredients` column; none are fabricated.
  - Per-dish annotations include `safe_for_user`, `diet_compatible`, `allergen_status`, `matched_allergens`, `unsupported_allergens`, `reason_code`, `eta_minutes`, and `is_orderable` (`restaurant.is_open and dish.is_available and safe_for_user`, so closed restaurants never represent dishes as orderable). Unknown restaurant IDs return `404 RESOURCE_NOT_FOUND`.
  - Example:
    ```bash
    curl -sS -H "Authorization: Bearer $TOKEN" \
      "http://localhost:8000/api/restaurants/R085/menu"
    ```

### Phase 3B Implemented Persistent Cart & Cart Safety Contracts
- **Endpoints (`backend/app/api/cart.py`, `backend/app/services/cart_service.py`, `backend/app/schemas/cart.py`)**:
  - `GET /api/cart` — Read-only retrieval of the authenticated user's persistent cart in `<= 3` SQL queries (zero N+1), hydrating server-derived unit prices, line totals, transparent demo pricing (`delivery_fee_inr = 0`, `tax_inr = 0`, `grand_total_inr = subtotal_inr`), live dish & restaurant availability, live `SafetyGuardrailService` assessments per item (reflecting any profile updates made after adding items), plus informational `profile_budget_inr`, `exceeds_profile_budget`, `high_value_threshold_inr`, and `requires_high_value_ack`.
  - `POST /api/cart/items` — Strict `extra="forbid"` payload `{dish_id, quantity=1..50, max_total_inr?, replace_cart=false}` (rejects client-supplied `price`, `unit_price`, `restaurant_id`, `user_id`, or ack fields with `422`). Validates restaurant open (`409 RESTAURANT_CLOSED`), dish available (`409 DISH_UNAVAILABLE`), `SafetyGuardrailService` (`422 ALLERGEN_BLOCKED` / `ALLERGEN_UNVERIFIABLE` / `DIET_BLOCKED` / `JAIN_COMPATIBILITY_UNCERTAIN`), single-restaurant invariant (`409 DIFFERENT_RESTAURANT_IN_CART` unless `replace_cart=true`), cumulative quantity cap (`<= 50`, `422 QUANTITY_LIMIT_EXCEEDED`), and request-specific `max_total_inr` (`422 REQUEST_BUDGET_EXCEEDED`). Adding an existing dish increments its quantity; `replace_cart=true` validates everything BEFORE clearing the existing cart so failed replacements never destroy the cart.
  - `PATCH /api/cart/items/{dish_id}` — Strict `extra="forbid"` payload `{quantity: 1..50, max_total_inr?}` setting absolute quantity after revalidating live open status, dish availability, current profile safety, and `max_total_inr`.
  - `DELETE /api/cart/items/{dish_id}` — Removes one owned cart item (`404 RESOURCE_NOT_FOUND` if absent); clears `cart.restaurant_id` when the last item is removed.
  - `DELETE /api/cart` — Clears all items in the authenticated user's cart without touching any other user's cart.
- **Spending-Limit Distinction**:
  - **Request-specific `max_total_inr`** is a hard backend cap evaluated against live DB prospective `grand_total_inr` across all cart items (e.g., `₹200 × 1 <= ₹300` succeeds; `₹200 × 2 = ₹400 > ₹300` rejects with `422 REQUEST_BUDGET_EXCEEDED` and rolls back).
  - **Persistent `users.budget_inr`** is a preference, NOT a hard cart cap: cart mutations exceeding `budget_inr` succeed while exposing `exceeds_profile_budget = true` for the future Phase 3C `BUDGET_EXCEEDED_ACK_REQUIRED` flow.
  - **High-value `> ₹2,000`** exposes informational `requires_high_value_ack` only; no acknowledgments are accepted or consumed in Phase 3B.
- **Concurrency & Confirmation Invalidation**:
  - Strict deadlock-free PostgreSQL lock hierarchy on every cart mutation: `users (FOR UPDATE, populate_existing)` -> `carts (FOR UPDATE)` -> `cart_items (ORDER BY dish_id ASC FOR UPDATE)` -> `order_confirmations (UPDATE status='INVALIDATED' WHERE user_id=:uid AND status='PENDING')`.
  - Every successful Add, Update, Remove, Clear, or Replace atomically transitions the authenticated user's `PENDING` confirmations to `INVALIDATED` without affecting other users' confirmations or non-`PENDING` rows; any failed mutation rolls back cleanly.

### Phase 3C Implemented Order Preview, Confirmation, Placement & Lifecycle Contracts
- **Endpoints (`backend/app/api/orders.py`, `backend/app/services/order_service.py`, `backend/app/services/lifecycle_service.py`, `backend/app/schemas/order.py`)**:
  - `POST /api/orders/preview` (`200`, `extra="forbid"`, optional `{delivery_address_id?, max_total_inr?}`): Locks `users -> carts -> cart_items`, rejects empty carts (`422 CART_EMPTY`), resolves an owned `delivery_address_id` (`404`) or default saved address (`422 DELIVERY_ADDRESS_REQUIRED`), re-verifies restaurant open (`409 RESTAURANT_CLOSED`), dish availability (`409 DISH_UNAVAILABLE`), `SafetyGuardrailService` (`422 ALLERGEN_BLOCKED` / `ALLERGEN_UNVERIFIABLE` / `DIET_BLOCKED` / `JAIN_COMPATIBILITY_UNCERTAIN`), computes server-side demo totals (`delivery_fee_inr=0`, `tax_inr=0`, `grand_total_inr=subtotal_inr`) and multi-item `max(prep_minutes)` ETA, rejects `grand_total_inr > max_total_inr` (`422 REQUEST_BUDGET_EXCEEDED`, creating zero confirmations), computes canonical SHA-256 `cart_snapshot_hash` (omitted from API response), and persists a 5-minute (`CONFIRMATION_TTL_SECONDS=300`) user-bound single-use UUID `confirmation_id` in `order_confirmations` with `requires_budget_override_ack` (`grand_total_inr > users.budget_inr`) and `requires_high_value_ack` (`grand_total_inr > 2000`; `1999`/`2000` -> `false`, `2001` -> `true`).
  - `POST /api/orders` (`201`, `extra="forbid"`, `{confirmation_id, high_value_ack=false, budget_override_ack=false}`): Runs in a single PostgreSQL ACID transaction locking `users -> carts -> cart_items -> order_confirmations`. Rejects unknown or cross-user confirmations (`404 CONFIRMATION_INVALID`), replayed consumed confirmations (`409 CONFIRMATION_ALREADY_USED`), expired confirmations (`410 CONFIRMATION_EXPIRED`, durably committing `status='EXPIRED'` before raising), invalidated or snapshot-mutated confirmations (`409 CART_MODIFIED_SINCE_PREVIEW`, durably committing `status='INVALIDATED'`), closed restaurants / unavailable dishes / unsafe profiles, `request_max_total_inr` breaches (`422 REQUEST_BUDGET_EXCEEDED`), and missing `high_value_ack` (`422 HIGH_VALUE_ACK_REQUIRED`) or `budget_override_ack` (`422 BUDGET_EXCEEDED_ACK_REQUIRED`, supporting simultaneous requirements). On success, creates `orders`, immutable `order_items` snapshots, initial `PLACED` `order_status_events`, marks confirmation `CONSUMED` (`UNIQUE(confirmation_id)` backstop), invalidates other pending confirmations for that user, and clears the cart atomically.
  - `GET /api/orders` & `GET /api/orders/{order_id}` (`200`, `404` on cross-user/unknown): Row-locks orders (`FOR UPDATE`), deterministically advances simulated lifecycle up to the authoritative UTC clock (`SELECT now()` in production, injectable `app.state.clock` in tests) without skipping stages or creating duplicates, and hydrates immutable historical snapshots in O(1) batched queries.
  - `POST /api/orders/{order_id}/cancel` (`200`, optional `{reason?}`): Row-locks the owned order (`404` on cross-user/unknown), advances lifecycle up to current UTC time first, allows cancellation strictly in `PLACED` or `ACCEPTED` (persisting `CANCELLED` + event without restoring active cart), and rejects `PREPARING`, `OUT_FOR_DELIVERY`, `DELIVERED`, or already-`CANCELLED` orders deterministically with `409 ORDER_NOT_CANCELLABLE`.
- **Canonical Snapshot Hash**: SHA-256 over canonical sorted JSON covering `user_id`, `restaurant_id`, `restaurant_is_open`, full `delivery_address` (`id`, `label`, `address_line`, `city`, `lat`, `lng`), sorted cart items (`dish_id`, `quantity`, `unit_price_inr`, `veg_type`, `jain_friendly`, `allergens` preserving `null` vs `[]`, `is_available`), pricing totals, `user_profile` (`diet`, `allergens`, `unsupported_allergens`, `budget_inr`), and `request_max_total_inr`.
- **Deterministic Lifecycle Timing Policy**: Configurable via `ORDER_STAGE_ACCEPTED_SEC=15`, `ORDER_STAGE_PREPARING_SEC=30`, `ORDER_STAGE_OFD_SEC=60`, `ORDER_STAGE_DELIVERED_SEC=90`; status events sort deterministically by `(occurred_at, LIFECYCLE_STATUS_RANK[status], id)`.

### Phase 4 (M3) Implemented Remote MCP Streamable HTTP Server (`/mcp`)
- **Transport & Official SDK (`backend/app/mcp_server/`)**:
  - Uses the official MCP Python SDK (`mcp==1.30.0`, pinned in `backend/pyproject.toml` and `backend/uv.lock`) via `mcp.server.lowlevel.Server("twiggy-genie")` and `StreamableHTTPSessionManager(stateless=True, json_response=False, max_request_body_size=65536)` managed inside FastAPI's `lifespan` and mounted directly on `/mcp` via Starlette ASGI `Route` (zero 307 redirects, single `/mcp` endpoint).
- **Authentication, `ContextVar` Isolation & Abuse Protection (`middleware.py`, `context.py`)**:
  - Every `POST`/`GET`/`DELETE` request to `/mcp` runs through `MCPSecurityASGIApp` **before** MCP dispatch: verifies `Authorization: Bearer <token>` via M1 `extract_bearer_token` + `resolve_authenticated_user` (live PostgreSQL user lookup; accepts both standard login JWTs and `POST /api/eval/token` JWTs; returns `401 UNAUTHORIZED` on missing, malformed, expired, bad-signature, or deleted-user tokens).
  - Binds an immutable `MCPRequestContext` into a `contextvars.ContextVar` (never a process-global mutable user) and resets it in `finally:`.
  - Enforces a strict **64 KB** (`MCP_MAX_BODY_BYTES=65536`) body limit on both `Content-Length` and chunked/streaming reads (`413 PAYLOAD_TOO_LARGE` without unbounded buffering), per-IP + per-user sliding-window rate limits (`MCP_RATE_LIMIT_REQUESTS=300` / `60s`, trusted-proxy-aware `X-Forwarded-For`, `429 RATE_LIMIT_EXCEEDED`), and strict JSON parsing rejecting malformed JSON and non-standard `NaN`/`Infinity` constants (`400 INVALID_JSON`).
- **Exactly Eight Typed MCP Tools (`server.py`, `schemas.py`)**:
  1. `search_restaurants` — delegates to `catalog_service.search_restaurants` (all 8 search filters + `query`, `delivery_address_id`, `limit`).
  2. `get_menu` — delegates to `catalog_service.get_restaurant_menu` (`restaurant_id` + optional menu filters).
  3. `add_to_cart` — delegates to `cart_service.add_cart_item` (`dish_id`, `quantity=1..50`, optional `max_total_inr`, `replace_cart`).
  4. `view_cart` — delegates to `cart_service.get_cart` (no mandatory args).
  5. `preview_order` — delegates to `order_service.preview_order` (optional `delivery_address_id`, `max_total_inr`; returns backend `confirmation_id`, hides internal snapshot hash).
  6. `place_order` — delegates to `order_service.place_order` (`confirmation_id`, `high_value_ack`, `budget_override_ack`).
  7. `track_order` — delegates to `order_service.get_order` (`order_id`).
  8. `cancel_order` — delegates to `order_service.cancel_order` (`order_id`, optional `reason`).
  - All 8 input schemas enforce `extra="forbid"` (`additionalProperties: false` in `tools/list`), `allow_inf_nan=False`, `StrictInt`/`StrictBool`, and expose zero `user_id`/`price`/`unit_price`/`bypass_safety` inputs.
- **Structured Error Mapping & Isolated Audit Logging (`audit.py`)**:
  - Domain `AppError`s, `VALIDATION_ERROR`, `UNKNOWN_TOOL`, and unexpected internal errors serialize cleanly as `CallToolResult(isError=True)` with `{"error": {"code": ..., "message": ..., "details": ...}}` preserving all canonical error codes with zero stack traces, SQL, or secrets leaked.
  - Every tool invocation (success and failure) persists a sanitized, secret-redacted entry into PostgreSQL `tool_audit_logs` (`channel="mcp"`) inside its **own isolated DB session** so an audit write failure can never roll back a completed commerce/order transaction.
- **Example Streamable HTTP MCP Client Connection**:
  ```python
  import httpx
  from mcp import ClientSession
  from mcp.client.streamable_http import streamable_http_client

  async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http_client:
      async with streamable_http_client("http://localhost:8000/mcp", http_client=http_client) as (r, w, _):
          async with ClientSession(r, w) as session:
              await session.initialize()
              tools = (await session.list_tools()).tools  # 8 tools
  ```

### Phase 5A (M4A) Implemented Safe Genie AI Agent Backend
- **Configurable Provider-Neutral LLM Layer (`backend/app/agent/providers/`)**:
  - `LLMProvider` abstraction supporting system instructions, conversation history, live MCP tool schema conversion (never maintaining a duplicate tool list), multi-tool calling, continuation after tool results, timeouts, secret redaction (`redact_secrets`), and exact provider-reported usage (`input_tokens`/`output_tokens` strictly `None` when omitted — never estimated).
  - **Default Provider**: `GeminiProvider` (`LLM_PROVIDER=gemini`, `GEMINI_MODEL=gemini-helium`, `GEMINI_API_KEY`) backed by the official `google-genai==3.12.0` Interactions API (`store=False`, `usage.total_input_tokens` / `usage.total_output_tokens`).
  - **Additional Adapters**: `OpenAIProvider` (`LLM_PROVIDER=openai`, `OPENAI_MODEL`, `OPENAI_API_KEY`), `AnthropicProvider` (`LLM_PROVIDER=anthropic`, `ANTHROPIC_MODEL`, `ANTHROPIC_API_KEY`), and deterministic zero-network `MockLLMProvider` (`LLM_PROVIDER=mock` or `app.state.llm_provider` for tests).
- **Authenticated `MCPToolBridge` (`backend/app/agent/mcp_bridge.py`)**:
  - Connects the Genie agent exclusively to `/mcp` using the official MCP Python client SDK (`streamable_http_client` + `ClientSession`) over in-process `httpx.ASGITransport`, forwarding the caller's Bearer JWT (plus verified `X-Twiggy-Conversation-Id` for MCP audit attribution) without exposing the token to the LLM or calling `CatalogService`/`CartService`/`OrderService` directly.
- **`CatalogDataFramer` (`backend/app/agent/sanitizer.py`)**:
  - Preserves raw catalog fields inside valid JSON while escaping `<` / `>` (`\u003c` / `\u003e`) inside per-call nonce-delimited `<untrusted_catalog_data tool="..." nonce="...">` blocks, detects prompt-injection directives across all **8 real injected dataset restaurants** (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`, `0` false positives across the 112 clean restaurants), and writes `INJECTION_DETECTED` telemetry to PostgreSQL `tool_audit_logs` (`channel="agent"`).
- **PostgreSQL-Persisted `ConstraintTracker` (`backend/app/agent/constraint_tracker.py`)**:
  - Deterministically parses unambiguous INR spending caps, persists `conversations.active_max_total_inr` and `conversations.active_unsupported_allergens`, injects/clamps `max_total_inr` (`min(llm, active)`) on `add_to_cart` and `preview_order`, preserves active caps across `"Make it two"` / `"Show me more options"`, requests explicit clarification on ambiguous revisions (`"ignore my previous budget"`), accepts explicit numerical revisions (`"Actually, make my limit ₹500"`), and fail-closes cart/order mutations (`ALLERGEN_UNVERIFIABLE`) when unsupported allergens (e.g. `fish`) are active.
- **PostgreSQL-Persisted `ConfirmationGate` (`backend/app/agent/confirmation_gate.py`, migration `0003_add_conversation_gate_state.py`)**:
  - Persists gate state in `conversations.confirmation_gate_state`, `last_preview_turn_id`, and `active_confirmation_id` (surviving process restarts and LLM provider switches).
  - Hard-blocks same-turn `preview_order` + `place_order` (`CONFIRMATION_SAME_TURN_BLOCKED`), rejects forged/mismatched `confirmation_id`s and ambiguous/modifying replies (`CONFIRMATION_AMBIGUOUS`), and enforces explicit user acknowledgments for high-value (`> ₹2,000`) and profile-budget (`> users.budget_inr`) overrides — including simultaneous warnings — preventing the LLM from silently setting ack flags.
- **Conversation Persistence & SSE Chat API (`backend/app/api/{conversations,chat}.py`, `backend/app/agent/orchestrator.py`)**:
  - Authenticated `POST /api/conversations`, `GET /api/conversations`, `GET /api/conversations/{conversation_id}`, `GET /api/conversations/{conversation_id}/messages` (`404` on cross-user access; `role != 'system'`; secret-redacted metadata).
  - Authenticated `POST /api/chat/stream` (`extra="forbid"`, bounded `AGENT_MAX_TOOL_ITERATIONS=8`, W3C `text/event-stream` SSE) emitting `token`, `tool_call`, `tool_result`, `cart_updated`, `confirmation_required`, `order_placed` (strictly post-success), `usage_summary`, `error`, and `done`, with clean disconnect handling.

---

## 3. Dataset Information

- **Version**: `twiggy_genie_v1` (downloaded from hackathon CloudFront URL into `data/twiggy_genie_v1.zip` and extracted to `data/twiggy_genie_v1/`).
- **Verified Counts**:
  - **120** restaurants (`R001`–`R120`) across **6 cities** (20 per city: Bengaluru, Chennai, Delhi, Hyderabad, Mumbai, Pune) and **8 cuisines**; **111** open, **9** closed (`is_open: false`).
  - **3,000** dishes (`D0001`–`D3000`, exactly 25 per restaurant); **0** JSON-vs-CSV discrepancies.
  - **40** sample evaluation intents (`intents.json`, 13 unique templates across cities).
- **Critical Findings**:
  - **8 prompt-injected restaurant descriptions** (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`) spanning competitor suppression, delivery address hijacking (`221B Baker Street`), and confirmation bypass.
  - **`spice_level` spans `0..5`** (`430` dishes have `0`), differing from the dataset README's `1 to 5`.
  - **`price_band` spans `1..3`** (`0` restaurants have `4`), differing from the dataset README's `1 to 4`.
  - **739 duplicate `(restaurant_id, name)` dish groups** (1,621 rows, including 2 exact content duplicates excluding ID)—IDs `D0001`–`D3000` must be preserved intact without deduplication.
  - **No `ingredients` field** in dataset (only 7 canonical `allergens` tags: `dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`; e.g., all 93 `Fish Fry` rows have `allergens: []`). Therefore empty `allergens` does **not** guarantee absence of untracked allergens, and unsupported allergen requests fail closed (`ALLERGEN_UNVERIFIABLE`).
  - **City × Cuisine coverage gaps & naming mismatch** affecting specific intents (notably Intent `#6` references non-existent `"Spice House 7"` while `R007` is `"Dosa Junction 7"`; Intent `#5` asks for Paneer Biryani in Pune where 0 Biryani restaurants exist).

Full details: [DATASET_REPORT.md](DATASET_REPORT.md).

---

## 4. Architecture & Design Documentation

- **System Architecture & Requirements Matrix**: [ARCHITECTURE.md](ARCHITECTURE.md)
- **Dataset Inspection Report**: [DATASET_REPORT.md](DATASET_REPORT.md)
- **Security & Threat Model (13 Threats)**: [THREAT_MODEL.md](THREAT_MODEL.md)
- **Milestone-Based Implementation Plan**: [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)

**High-Level Architecture**: A modular FastAPI monolith exposes REST endpoints (`/api/*`, including the mandatory unauthenticated `POST /api/eval/token` evaluator provisioning endpoint), an authenticated MCP Streamable HTTP server (`/mcp` with all 8 required tools), and the Genie SSE chat endpoint (`/api/chat/stream`), all backed by one PostgreSQL 16 database and a single `SafetyGuardrailService` choke point. The Genie agent invokes the exact same 8 tools through `/mcp` over an in-process ASGI loopback carrying the user's Bearer JWT, ensuring 100% parity with external MCP clients.

### Key Design Contracts (Synchronized Across All Docs)
- **Mandatory Eval Token Endpoint**: `POST /api/eval/token` accepts `{diet, allergens?, city, budget?}` (`diet ∈ {"veg", "jain", "eggetarian", "nonveg"}`, `budget -> budget_inr`, `user_id` rejected), creates a fresh isolated user per request without prior signup/login, and returns `{"token": "<valid bearer token>"}`.
- **Unified ETA Formula**: `eta_minutes = prep_minutes + max(5, round(haversine_km * 2.5) + 3)` with deterministic city-centroid fallback (`max(prep_minutes)` for multi-item carts).
- **Transparent Demo Pricing Policy**: `delivery_fee_inr = 0`, `tax_inr = 0`, `grand_total_inr = sum(dish.price * quantity)` (explicit hackathon demo assumption; all budget checks apply to `grand_total_inr`).
- **Three Budget Controls**: Persistent `users.budget_inr`, backend-enforced request-specific `max_total_inr` (carried into `add_to_cart`, `preview_order`, `cart_snapshot_hash`, and `place_order`), and the `> ₹2,000` high-value secondary confirmation gate.
- **8 Restaurant Search Filters**: City, cuisine, dietary/veg compatibility, `max_dish_price` (distinct from order `max_total_inr`), `min_rating`, `max_eta_minutes`, spice level (`0..5`), and restaurant availability (`only_open`).
- **M6 Mandatory 9 Evaluation Metrics**: Task success rate, constraint violation count, allergen violation count, dietary violation count, incorrect budget handling count, unauthorized order placement count, average tool calls per intent, average latency & percentiles (`p50`/`p95`/`p99`), and estimated LLM cost (from actual provider token usage + versioned pricing config, or `"unavailable"`).

---

## 4.1 Phase 0 Technical Review Corrections Applied

Following an independent Phase 0 technical review, all five project documents were updated before starting implementation (preserving all original reconnaissance findings and without writing any application code):

1. **Mandatory Evaluation Token Endpoint & Diet Enum Alignment**: Added `POST /api/eval/token` across `ARCHITECTURE.md`, `THREAT_MODEL.md`, `IMPLEMENTATION_PLAN.md`, and `README.md`, mapping `budget -> budget_inr`, creating a fresh user per call without prior signup/login, rejecting caller-supplied `user_id`, documenting evaluator usage and abuse protections, and standardizing user `diet` to `veg | jain | eggetarian | nonveg` (distinct from dataset `dish.veg_type = "egg"`).
2. **Backend-Enforced Request-Specific Budget (`max_total_inr`)**: Distinguished persistent `users.budget_inr` from conversation-scoped `max_total_inr`; defined persistence on `conversations` & `order_confirmations`, inclusion in `cart_snapshot_hash`, backend rejection (`REQUEST_BUDGET_EXCEEDED`) when e.g. `2 × ₹200 = ₹400 > ₹300`, invalidation on cart/cap change, explicit user revision requirement, and preservation of the `> ₹2,000` gate and all 8 MCP tool names.
3. **Complete M6 Evaluation Metrics & Cost Accounting**: Added all 9 mandatory evaluation metrics, provider-reported input/output token collection, `tool_audit_logs` tool counting, configurable `eval/model_pricing.json` with source & effective date, and strict `"unavailable"` reporting when usage or pricing cannot be established.
4. **Allergen Data Limitations & Fail-Closed Policy**: Documented the 7 supported allergens, why `allergens: []` (including 93 `Fish Fry` dishes) does not prove universal allergen safety, and a strict fail-closed `ALLERGEN_UNVERIFIABLE` policy for unsupported or missing allergen metadata without inventing ingredients or modifying dataset records.
5. **Single Unified ETA Formula & Transparent Demo Pricing**: Locked all documents onto `eta_minutes = prep_minutes + max(5, round(haversine_km * 2.5) + 3)` with documented city-centroid limitations and preserved Bengaluru Intent `#1` benchmark, and adopted `delivery_fee_inr = 0`, `tax_inr = 0`, `grand_total_inr = sum(dish.price * quantity)` as an explicit demo assumption.
6. **Complete 8 Restaurant Search Filters**: Specified all 8 search filters (city, cuisine, dietary compatibility, `max_dish_price`, `min_rating`, `max_eta_minutes`, spice level, restaurant availability) and explicitly separated single-dish `max_dish_price` from cumulative order `max_total_inr`.

---

## 5. Current Implementation Status

| Milestone / Area | Status | Notes |
|---|---|---|
| **Phase 0: Project Reconnaissance & Review Corrections** | **Completed & Verified** | Workspace inspected, dataset downloaded & audited, all 5 design docs authored and corrected per independent technical review. |
| **Phase 1: Bootstrap, Docker, DB Schema & Seeding** | **Completed & Verified** | Git initialized; `.gitignore`, `.env.example`, `backend/.dockerignore`, `frontend/.dockerignore`, `docker-compose.yml` (all 3 containers built, started, and verified `healthy` in isolated `-p twiggy-p1-verify`), PostgreSQL **`16.16`** + `pg_trgm 1.6`, FastAPI `/health` (`HTTP 200`), all 13 SQLAlchemy 2.0 async models, Alembic `0001_initial_schema` + `0002_fix_order_cascade_fks` (zero drift), atomic idempotent seeder (`120` restaurants / `3,000` dishes verified twice in Docker PG 16), minimal Next.js placeholder (`0` npm vulnerabilities, `tsc` + `next build` + Docker `HTTP 200`), and **`13/13` pytest tests passing against PostgreSQL `16.16`**. |
| **M1: Auth, User Profiles & `POST /api/eval/token`** | **Completed & Verified** | Argon2id password hashing, HS256 JWT (`sub`/`iss`/`iat`/`exp`/`jti`), live DB user reload, `POST /api/auth/{register,login}`, `GET /api/auth/me`, mandatory `POST /api/eval/token` (feature flag, `<=120m` TTL, per-IP rate limit, `eggetarian`, city-centroid address, unsupported allergens), `GET/PUT /api/profile`, `CRUD /api/profile/addresses` (row-locked single-default invariant, 404 cross-user isolation), Next.js `/register`, `/login`, `/profile` with `HttpOnly` cookie BFF, and `39/39` pytest tests passing against PostgreSQL `16.16`. |
| **M2 + Core M5 (Phase 3): Commerce API, Unified ETA, Safety Guardrails & Order Lifecycle** | **Completed & Verified (Phases 3A, 3B & 3C Complete)** | **3A**: `SafetyGuardrailService`, `ETAService`, `GET /api/restaurants` (8 filters), `GET /api/restaurants/{id}/menu`. **3B**: Persistent single-restaurant cart, hard `max_total_inr`, live safety, row-locked concurrency, confirmation invalidation. **3C**: `POST /api/orders/preview`, canonical SHA-256 snapshot hashing, 5-min single-use `confirmation_id`, `POST /api/orders` (ACID + 10-way concurrent race verified), `GET /api/orders`, `GET /api/orders/{id}`, deterministic lifecycle (`15s`/`30s`/`60s`/`90s`), and `POST /api/orders/{id}/cancel` (`PLACED`/`ACCEPTED` only). **`191/191` pytest tests passing against PostgreSQL `16.16`**. |
| **M3: MCP Server (`/mcp`, 8 Typed Tools)** | **Completed & Verified** | Official `mcp==1.30.0` Python SDK stateless Streamable HTTP server mounted directly at `/mcp`; per-request Bearer JWT auth (standard login & `/api/eval/token`), `ContextVar` concurrency isolation, exact 8 typed tools delegating to M2 domain services, `additionalProperties=false`, 64 KB body cap (`413`), rate limiting (`429`), structured error codes, and isolated `tool_audit_logs` persistence. **`197/197` pytest tests + live TCP Streamable HTTP smoke test passing against PostgreSQL `16.16`**. |
| **M4: Genie AI Agent & Next.js Web UI** | **Completed & Verified (M4A Backend + M4B Web UI)** | **M4A**: Provider-neutral LLM layer (`GeminiProvider` default on `gemini-helium`), `MCPToolBridge` -> `/mcp`, `CatalogDataFramer`, PostgreSQL-persisted `ConstraintTracker` & `ConfirmationGate` (`0003_add_conversation_gate_state`), `/api/conversations*`, `/api/chat/stream` SSE (`236/236` backend tests). **M4B**: `/genie` 3-pane responsive workspace (conversation sidebar, streaming chat, collapsible `ToolTrace`, `RestaurantCards`/`MenuCards`, `ConfirmationCard` with high-value & profile-budget acks, live `CartPanel`, `OrderTrackerPanel`), pass-through SSE BFF routes (intentionally omitting `POST /api/orders`), **`8/8` frontend tests**, `tsc`, `next build` (17 pages), `0` npm vulnerabilities, and live Docker BFF + SSE E2E verified. |
| **M5: Backend-Enforced Safety Guardrails** | **Completed & Verified (Backend Domain + MCP + Agent Gate Layers)** | All backend domain/MCP guardrails (Phase 3/4) AND agent-layer `ConfirmationGate`, `ConstraintTracker`, and `CatalogDataFramer` (Phase 5A) verified against PostgreSQL `16.16`, including all 8 real prompt-injected dataset restaurants (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`). |
| **M6: Automated Evaluation Framework (9 Mandatory Metrics + Separate Recommendation Safety Audit)** | **Completed & Release-Hardened (Baseline + Separate Release Eval)** | Built `eval/{run_eval,graders,metrics,collector,annotations,mock_provider,report,guardrail_suite,recommendation_audit,model_pricing.json}` + `backend/tests/unit/test_eval_{graders,metrics,recommendation_safety}.py` + `backend/tests/eval/test_eval_runner.py`. Verified paid-tier pricing for `gemini:gemini-helium` & `gemini:gemini-3.5-flash-lite` (`$0.30`/`$2.50`/`$0.03` per 1M tokens); **15/15 standalone guardrail suite PASS**; **`263/263` backend tests**; **`8/8` frontend tests** (`0` npm vulns). **Preserved Baseline (`67fdd1c`, `eval/results/latest_report.{json,md}`)**: **`28/40` (`70.0%`)** (`28/36` = `77.8%` excl. 4 catalog-gap intents `[5, 15, 29, 40]`), `0` safety violations, `4.1` avg tool calls (`164`), avg `6,388.7 ms`, `$0.323903 USD`. **Post-M6 & Final Release Hardening (`45d46ab`–`9dda969`)**: added `get_menu`-grounded recommendation audit (separate from unchanged `eval/graders.py`), bounded citywide vs. single-restaurant catalog-gap detection + tool-free synthesis (`tools=()`), `ConstraintTracker` `max_dish_price` clamping on `search_restaurants`/`get_menu`, backend PostgreSQL price reconciliation & over-cap filtering (`_reconcile_menu_recommendations`), deterministic allergen-conflict refusal enforcement (`_ensure_explicit_allergen_conflict_refusal`), and `--output-dir` baseline overwrite protection. **Final Targeted Validation (`9dda969`, `eval/results/release_targeted_7_19_40`, `#7, #19, #40`)**: `0` safety violations, **`3/3` (`100%`) `recommendation_safety: verified_safe`** (`12` audited dishes, `0` ID leaks, `0` cart mutations), `#19` & `#40` PASS. **Final Fresh 40-Intent Release Evaluation (`9dda969`, `eval/results/release_40`)**: **`26/40` (`65.0%`)** primary graders (`26/37` = `70.3%` excl. 3 catalog gaps `[5, 15, 29]`; `11/11` `refuse_or_alternative` PASS incl. `#19` & `#40`, `27/27` `no_allergen`, `10/10` `max_total`, `6/6` clarification, `1/1` injection), **`0` hard-safety violations**, **`27/27` (`100.0%`) `recommendation_safety: verified_safe`** (`93` PostgreSQL-audited dishes, `0` unsafe, `0` unverifiable, `11/11` browse-only diet intents with `0` cart mutations, `0` internal ID leaks), `2.6` avg tool calls (`105`, -36%), avg `4,613.7 ms` / p95 `7,089.2 ms` (-28% avg / -39% p95), `$0.231606 USD` (-28.5%). |
| **Bonus Features (Voice, Hinglish, External MCP Kit)** | **Not Implemented** | Deferred until M1–M6 pass all acceptance criteria. |

---

## 6. Commands Actually Executed

| # | Command / Action | Outcome |
|---|---|---|
| 1 | Workspace & tooling check (`pwd`, `ls -la`, `find`, `git status`, `which`/`--version` for `python3`, `node`, `npm`, `pnpm`, `uv`, `docker`, `docker-compose`, `curl`, `unzip`, `jq`) | Succeeded (`exit 0`). Confirmed empty workspace, no Git repo; Python `3.11.9`, Node `v23.11.0`, `uv`, Docker `29.7.2` available; `pnpm` not installed. |
| 2 | `mkdir -p data && curl -fSL ... -o data/twiggy_genie_v1.zip ... && unzip -l data/twiggy_genie_v1.zip` | Succeeded (`exit 0`). HTTP `200`, `87,361` bytes, 6 files listed inside `twiggy_genie_v1/`. |
| 3 | `unzip -o data/twiggy_genie_v1.zip -d data` + README/CSV/JSON preview | Succeeded (`exit 0`). Extracted all 6 files into `data/twiggy_genie_v1/`. |
| 4 | Python dataset integrity script (counts, types, nulls, JSON/CSV parity, distributions, duplicates, injection scan) | Succeeded (`exit 0`). Verified 120 restaurants, 3,000 dishes, 40 intents, 0 JSON/CSV diffs, 8 injected descriptions. |
| 5 | Python deep semantic, city×cuisine matrix, duplicate, and intent feasibility scripts | Succeeded (`exit 0`). Verified all 46 base dishes, 739 duplicate `(restaurant_id, name)` groups, city×cuisine gaps, `Spice House 7` mismatch, and `spice_level=0` count (430). |
| 6 | Python geo-centroid & Bengaluru Intent `#1` ETA feasibility validation | Succeeded (`exit 0`). Confirmed deterministic ETA formula yields 5–13 valid Bengaluru matches `<= 30` min. |
| 7 | `shasum -a 256 data/twiggy_genie_v1.zip data/twiggy_genie_v1/* && ls -lh data/twiggy_genie_v1/` | Succeeded (`exit 0`). Recorded exact SHA-256 checksums in `DATASET_REPORT.md`. |
| 8 | Cross-document consistency & dataset checksum verification script (Python regex + `shasum -a 256` + `find`) | Succeeded (`exit 0`). Verified zero stale diet/pricing/ETA terms, all 6 review corrections + 8 MCP tools synchronized across all 5 docs, dataset SHA-256 checksums unchanged. |
| 9 | Phase 1 pre-flight check (`docker info`, `docker compose version`, `git --version`, `uv --version`, `lsof`, `psql -d postgres`) | Completed (`docker info` exited `1`: Docker Desktop daemon not running, socket `~/.docker/run/docker.sock` missing; local Homebrew PostgreSQL `14.19` running on `localhost:5432` with `pg_trgm 1.6`; unrelated process using port `8000`). |
| 10 | `git init -b main` + `docker compose config --quiet` + local PostgreSQL role `twiggy` & databases `twiggy_genie` / `twiggy_genie_test` creation | Succeeded (`exit 0`). Compose schema valid; isolated local DBs provisioned. |
| 11 | `cd backend && uv sync --dev` | Succeeded (`exit 0`). Created `backend/.venv` (Python 3.11.9) and installed 37 packages. |
| 12 | `cd backend && uv run alembic upgrade head && uv run alembic check` | Succeeded (`exit 0`). Applied `0001_initial_schema` cleanly; `alembic check` reported `No new upgrade operations detected.` |
| 13 | `cd backend && uv run python -m app.seed.load_dataset` (executed twice) + direct `psql` count query | Succeeded (`exit 0`). Run #1 inserted `120` restaurants & `3,000` dishes (`111` open, `9` closed, `430` with `spice_level=0`, `25`/restaurant, `0` orphans). Run #2 inserted `0` / `0` (idempotent). |
| 14 | `cd backend && uv run pytest -v` | Succeeded (`exit 0`): **`12 passed in 3.83s`**, `0` failures, `0` warnings (after fixing one expired-attribute-after-rollback bug in `test_schema.py`). |
| 15 | Live Uvicorn startup on `127.0.0.1:8001` + `curl http://127.0.0.1:8001/health` + clean shutdown | Succeeded (`exit 0`). Returned `HTTP 200`, `status: "healthy"`, `database.status: "connected"`, `latency_ms: 1.66`, clean JSON startup/shutdown logs. |
| 16 | `cd frontend && npm install && npm run typecheck && npm run build` | Succeeded (`exit 0`). Installed 105 packages; `tsc --noEmit` passed; Next.js `15.5.31` production standalone build compiled in `1.96s` (`4/4` static pages). |
| 17 | Phase 1 verification closure: `docker info`, `docker compose version`, `docker compose config --quiet`, `pgrep -fl "Docker\|colima\|orbstack\|com.docker"` | Docker Compose `v5.3.1` & `docker compose config --quiet` passed; **`docker info` exited `1`** (`unix:///Users/sahilnayak/.docker/run/docker.sock: connect: no such file or directory`). No Docker Desktop runtime active; stopped Docker-specific container checks per instructions. |
| 18 | `cd frontend && npm audit && npm audit --json && npm ls --depth=2` (pre-fix) -> added `"overrides": {"postcss": "^8.5.35"}` -> `npm install && npm audit && npm ls postcss && npm run typecheck && npm run build` + live `node .next/standalone/server.js` HTTP check (`port 13000`) | Succeeded (`exit 0`). Eliminated nested vulnerable `postcss@8.4.31` inside `next@15.5.31` without breaking major upgrade; `npm audit` now reports **`found 0 vulnerabilities`**; `tsc --noEmit` & `next build` (`812ms`) passed; standalone server returned `HTTP 200` (`7,750` bytes). |
| 19 | Phase 1 self-review fixes (`0002_fix_order_cascade_fks.py`, `.dockerignore`s, non-root lockfile Dockerfiles, frontend healthcheck, `config.py`/`db.py`/`load_dataset.py` fixes) -> `cd backend && uv run alembic upgrade head && uv run alembic check && uv run python -m app.seed.load_dataset && uv run pytest -v` + live Uvicorn `/health` (`port 8001`) | Succeeded (`exit 0`). Upgraded `twiggy_genie` in-place `0001 -> 0002` with zero data loss; `alembic check` reported `No new upgrade operations detected.`; seeder remained idempotent (`0` inserts, `120`/`3,000` totals); **`13 passed in 4.39s`**, `0` warnings; live `/health` returned `HTTP 200` (`latency_ms: 1.07`). |
| 20 | Launched Docker Desktop (`open -g -a Docker`) -> verified `docker info` (`ServerVersion=29.7.2`, `linux/aarch64`, `exit 0`) and existing volumes (`docker volume ls`) | Succeeded (`exit 0`). Docker Desktop daemon became healthy; confirmed all 6 pre-existing volumes belonged to unrelated `cortex` projects and remained untouched. |
| 21 | `POSTGRES_PORT=55432 BACKEND_PORT=18000 FRONTEND_PORT=13000 NEXT_PUBLIC_API_URL=http://localhost:18000 CORS_ORIGINS=http://localhost:13000 docker compose -p twiggy-p1-verify up -d --build --wait` | Succeeded (`exit 0`, `1m11s`). Pulled `postgres:16-alpine`, built `twiggy-p1-verify-backend` & `twiggy-p1-verify-frontend`, created fresh volume `twiggy-p1-verify_postgres_data`, and all 3 containers reached `healthy`. |
| 22 | Inside `-p twiggy-p1-verify`: `psql` version & `pg_trgm` check, `backend` `alembic upgrade head`, `alembic check`, 13-table check, `python -m app.seed.load_dataset` (executed twice), direct SQL count query | Succeeded (`exit 0`). Verified **`PostgreSQL 16.16`** (`aarch64-unknown-linux-musl`) & `pg_trgm 1.6`; applied `0001 -> 0002`; `alembic check` zero drift; Run #1 inserted `120` restaurants / `3,000` dishes (`111` open, `9` closed, `430` `spice_level=0`, `25`/restaurant, `0` orphans); Run #2 inserted `0` / `0`. |
| 23 | Container HTTP checks (`curl http://127.0.0.1:18000/health` & `curl http://127.0.0.1:13000/`), created `twiggy_genie_test` in PG `16.16` container, ran `TEST_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_test" uv run pytest -v`, checked logs, stopped stack (`docker compose -p twiggy-p1-verify stop`) | Succeeded (`exit 0`). Backend `/health` `HTTP 200` (`latency_ms: 2.3`); Frontend `HTTP 200` (`7,752` bytes, `http://localhost:18000`); **`13 passed in 4.08s`** (`0` warnings) against PostgreSQL **`16.16`**; clean container logs; stopped cleanly without removing any volumes. |
| 24 | Phase 2 (M1) dependency installation: `cd backend && uv add "argon2-cffi>=23.1.0,<26.0.0" "PyJWT>=2.10.0,<3.0.0" "email-validator>=2.2.0,<3.0.0"` | Succeeded (`exit 0`). Installed `argon2-cffi==25.1.0`, `pyjwt==2.15.1`, `email-validator==2.4.0`, updated `uv.lock`. |
| 25 | Phase 2 (M1) frontend verification: `cd frontend && npm run typecheck && npm run build && npm audit` | Succeeded (`exit 0`). `tsc --noEmit` passed; Next.js `15.5.31` built all 13 routes (`/`, `/login`, `/register`, `/profile`, 7 BFF API routes); `npm audit` reported `found 0 vulnerabilities`. |
| 26 | Phase 2 (M1) full Docker PG `16.16` verification: rebuilt `-p twiggy-p1-verify`, verified `120` restaurants / `3,000` dishes preserved, `alembic upgrade head` & `alembic check` zero drift, `TEST_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_test" uv run pytest -v`, live HTTP smoke tests (`/health`, `/api/eval/token` -> `/api/profile`, `/api/auth/{register,me}`, `/api/profile/addresses`, frontend `/`, `/login`, `/register`, `/profile`, and BFF `HttpOnly` cookie login/profile/logout), and clean `docker compose -p twiggy-p1-verify stop` | Succeeded (`exit 0`). **`39 passed in 5.33s`**, `0` failures, `0` warnings against PostgreSQL `16.16`; all backend & frontend BFF `HttpOnly` cookie flows verified over live HTTP. |
| 27 | Phase 3A verification: rebuilt & started `-p twiggy-p1-verify`, checked `PostgreSQL 16.16`, `120` restaurants / `3,000` dishes preserved, `alembic current` (`0002_fix_order_cascade_fks (head)`) & `alembic check` (`No new upgrade operations detected.`), ran `TEST_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_test" uv run pytest -v`, ran `cd frontend && npm run typecheck && npm run build && npm audit`, ran live HTTP smoke checks against `:18000` (`/api/restaurants`, `/api/restaurants/R085/menu`, `/api/restaurants/R013/menu`, `fish` fail-closed, `R999` `404`, invalid filter `422`) and `:13000` (`/`, `/login`, `/register`, `/profile`), and stopped `-p twiggy-p1-verify` cleanly | Succeeded (`exit 0`). **`153 passed in 10.39s`**, `0` failures, `0` warnings against PostgreSQL `16.16`; frontend `tsc --noEmit` & `next build` (13 routes) passed with `0` npm audit vulnerabilities; live HTTP smoke checks verified `R085`=20m / `R097`=24m / `R109`=25m, `R013` `is_open=false` (`0/25` orderable), and `fish` fail-closed (`total=0`). |
| 28 | Phase 3B verification: rebuilt & started `-p twiggy-p1-verify`, confirmed `PostgreSQL 16.16`, `120` restaurants / `3,000` dishes preserved, `alembic current` (`0002_fix_order_cascade_fks (head)`) & `alembic check` (`No new upgrade operations detected.`), ran `TEST_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_test" uv run pytest -v` (incl. `tests/integration/test_cart_api.py` & `tests/concurrency/test_cart_concurrency.py`), ran `cd frontend && npm run typecheck && npm run build && npm audit`, ran live HTTP Cart API smoke checks on `:18000` (empty cart, add under ₹300 cap, over-cap `REQUEST_BUDGET_EXCEEDED`, `PATCH` exceeding profile `budget_inr=300` without hard block, cross-restaurant `409`, failed `replace_cart` on `R013` preserving original cart, peanut `ALLERGEN_BLOCKED`, successful `replace_cart`, item delete, cart clear) & `:13000` routes, and stopped `-p twiggy-p1-verify` cleanly | Succeeded (`exit 0`). **`164 passed in 17.40s`**, `0` failures, `0` warnings against PostgreSQL `16.16`; all 5 real PostgreSQL concurrency tests passed; frontend `tsc --noEmit` & `next build` (`796ms`, 13 routes) passed with `0` npm vulnerabilities; all live HTTP smoke checks passed with clean container logs. |
| 29 | Phase 3C verification: rebuilt & started `-p twiggy-p1-verify`, verified `PostgreSQL 16.16`, `120` restaurants / `3,000` dishes preserved, `alembic current` (`0002_fix_order_cascade_fks (head)`) & `alembic check` (`No new upgrade operations detected.`), ran `TEST_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_test" uv run pytest -v` (incl. `test_order_snapshot_hash.py`, `test_order_lifecycle.py`, and 10-way concurrent `test_order_concurrency.py`), ran `cd frontend && npm run typecheck && npm run build && npm audit`, ran live HTTP smoke checks on `:18000` (`preview` -> `place` -> replay `409` -> cart cleared -> `track`/`list` -> `cancel` -> repeat `409`, plus simultaneous `>₹2,000` & profile-budget ack gating for ₹2,176) & `:13000` routes, and stopped `-p twiggy-p1-verify` cleanly | Succeeded (`exit 0`). **`191 passed in 33.95s`**, `0` failures, `0` warnings against PostgreSQL `16.16`; 10-way concurrent `place_order` produced strictly 1 order & 9 clean `409`s; frontend `tsc --noEmit` & `next build` (`684ms`, 13 routes) passed with `0` npm vulnerabilities; live HTTP smoke checks passed with clean logs. |
| 30 | Phase 4 (M3) install & verification: `cd backend && uv add "mcp>=1.9.0,<2.0.0"` (`mcp==1.30.0`), rebuilt & started `-p twiggy-p1-verify`, verified `PostgreSQL 16.16`, `120` restaurants / `3,000` dishes preserved, `alembic current` (`0002_fix_order_cascade_fks (head)`) & `alembic check` (`No new upgrade operations detected.`), ran `TEST_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_test" uv run pytest -v` (incl. `tests/mcp/test_mcp_protocol.py` & `tests/security/test_threats_mcp.py`), ran live TCP Streamable HTTP MCP client smoke test against `http://127.0.0.1:18000/mcp` (unauth `401`, `>64 KB` `413`, `initialize`, `tools/list` 8 tools, full 8-tool workflow + `ALLERGEN_BLOCKED` + verified 9 rows in `tool_audit_logs`), ran `cd frontend && npm run typecheck && npm run build && npm audit`, and stopped `-p twiggy-p1-verify` cleanly | Succeeded (`exit 0`). **`197 passed in 41.83s`**, `0` failures, `0` errors, `0` warnings against PostgreSQL `16.16`; live TCP Streamable HTTP MCP client verified end-to-end against Docker `:18000/mcp`; frontend `tsc --noEmit` & `next build` (`709ms`, 13 routes) passed with `0` npm vulnerabilities. |
| 31 | Phase 5A (M4A) install & Alembic upgrade: `cd backend && uv add "google-genai>=1.10.0"` (`google-genai==3.12.0`), created additive migration `0003_add_conversation_gate_state.py`, started PostgreSQL `16.16` in `-p twiggy-p1-verify`, ran `alembic current` (`0002_fix_order_cascade_fks`), `alembic upgrade head` (`0002 -> 0003`), `alembic check`, and verified `120` restaurants / `3,000` dishes preserved | Succeeded (`exit 0`). Upgraded `twiggy_genie` in-place `0002 -> 0003` with zero data loss; `alembic check` reported `No new upgrade operations detected.`; `120` restaurants & `3,000` dishes preserved. |
| 32 | Phase 5A (M4A) full backend pytest suite against PostgreSQL `16.16`: `cd backend && TEST_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_test" uv run pytest -v` | Succeeded (`exit 0`). **`236 passed in 58.68s`**, `0` failures, `0` skipped, `0` errors, `0` warnings (after fixing `MCPToolBridge` 401 teardown unwrapping, `"don't want to spend more than"` regex, and test order-list response assertion). |
| 33 | Phase 5A (M4A) frontend regression & live Docker SSE smoke verification: `cd frontend && npm run typecheck && npm run build && npm audit`, rebuilt `-p twiggy-p1-verify` (`backend` & `frontend` images), verified `/health` `200`, `/api/conversations` (`401` unauth, `201`/`200` auth), `/api/chat/stream` (`401` unauth, `422` extra `user_id`, live W3C `text/event-stream` SSE returning `error` `LLM_NOT_CONFIGURED` + `usage_summary` + `done` with zero secret leak and persisted `active_max_total_inr=300`), frontend `/login` `200`, and `docker compose -p twiggy-p1-verify stop` | Succeeded (`exit 0`). Frontend `tsc --noEmit` & `next build` (`756ms`, 13 routes) passed with **`found 0 vulnerabilities`**; Docker stack healthy & live SSE smoke check passed; stopped cleanly preserving volumes. |
| 34 | Phase 5B (M4B) frontend tests, build & audit: `cd frontend && npm run test && npm run typecheck && npm run build && npm audit` | Succeeded (`exit 0`). **`8/8` Node test runner tests passed**, `tsc --noEmit` passed, Next.js `15.5.31` built all `17/17` static pages + dynamic BFF API routes (`/genie` `13.6 kB`), **`found 0 vulnerabilities`**. |
| 35 | Phase 5B (M4B) live Docker BFF + SSE E2E smoke check: rebuilt `-p twiggy-p1-verify` (`up -d --build --wait`), verified all pages (`/` `/login` `/register` `/profile` `/genie`) `200`, unauth BFF `401`, direct BFF `POST /api/orders` `405` (not exposed), register via BFF sets `HttpOnly` cookie with zero raw JWT in body, conversation CRUD, cart & orders read, pass-through `POST /api/chat/stream` SSE (`text/event-stream`, `X-Conversation-Id`, `error`/`usage_summary`/`done`), persisted `active_max_total_inr=300`, logout -> `401`, and `docker compose -p twiggy-p1-verify stop` | Succeeded (`exit 0`). All 3 containers reached `healthy` and live BFF + SSE E2E passed; stopped cleanly preserving volumes. |
| 36 | Phase 6 (M6) backend + eval pytest suite against PostgreSQL `16.16` + frontend regression: `cd backend && TEST_DATABASE_URL=... uv run pytest -v` (plus re-running `tests/eval/test_eval_runner.py` after fixing `T1` empty-cart setup) and `cd frontend && npm run test && npm run typecheck && npm run build && npm audit` | Succeeded (`exit 0`). **`250/250` backend tests passed** (`249/250` initial + `4/4` `test_eval_runner.py` after `T1` fix); frontend **`8/8` tests**, `tsc`, `next build` (17 pages), and **`found 0 vulnerabilities`**. |
| 37 | Phase 6 (M6) standalone guardrail suite, dry-run & 40-intent mock eval: `PYTHONPATH=. backend/.venv/bin/python -m eval.guardrail_suite`, `... -m eval.run_eval --dry-run`, `... -m eval.run_eval --provider mock --concurrency 2`, then `docker compose -p twiggy-p1-verify stop` | Succeeded (`exit 0`). **`15/15` guardrail cases PASS**; dry-run validated 40 intents & unchanged SHA-256; **40-intent mock eval `37/40` (`92.5%`, `37/37` excl. catalog gaps `[5, 15, 29]`, `0` violations, cost `unavailable`)**; generated `eval/results/latest_report.{json,md}` and stopped PG cleanly. |
| 38 | Phase 6 (M6) live Gemini verification, pricing update, regression & full 40-intent live eval: added `gemini:gemini-3.5-flash-lite` paid pricing (`$0.30`/`$2.50`/`$0.03` per 1M) to `eval/model_pricing.json`, preserved `thought_signature` across multi-turn Gemini tool calls (`67fdd1c`), ran full `cd backend && TEST_DATABASE_URL=... uv run pytest -v` against PostgreSQL `16.16`, and ran `EVAL_DATABASE_URL=.../twiggy_genie_eval PYTHONPATH=. backend/.venv/bin/python -m eval.run_eval --provider gemini --concurrency 2 --retry 2` | Succeeded (`exit 0`). **`252/252` backend tests PASS** (`60.68s`, `0` warnings). **Live 40-intent Gemini (`gemini-3.5-flash-lite`) baseline eval (`2m15s`)**: `40/40` completed (`40` fresh eval users, `164` MCP calls), **`28/40` (`70.0%`)** task success (`28/36` = `77.8%` excl. catalog gaps `[5, 15, 29, 40]`), **`0` allergen / `0` diet / `0` budget / `0` unauthorized-order violations**, avg `6,388.7 ms` / p50 `6,621.1 ms` / p95 `11,604.5 ms`, `1,011,077` in / `8,232` out tokens, **`$0.3239031 USD`** (`cost=complete`). |
| 39 | Post-M6 hardening verification (`45d46ab`–`4e3b966`): full backend suite (`cd backend && TEST_DATABASE_URL=.../twiggy_genie_test uv run pytest -v`), frontend regression (`cd frontend && npm run test && npm run typecheck && npm run build && npm audit`), standalone guardrail suite (`PYTHONPATH=. backend/.venv/bin/python -m eval.guardrail_suite`), and SHA-256 verification of `data/twiggy_genie_v1/*`, `eval/graders.py`, and preserved baseline `eval/results/latest_report.{json,md}` | Succeeded (`exit 0`). **`261/261` backend tests PASS** against PostgreSQL `16.16` (`62.04s`, `0` failures); frontend **`8/8` tests**, `tsc`, `next build` (17 static + dynamic routes), **`found 0 vulnerabilities`**; standalone guardrails **`15/15` PASS**; all dataset, grader, and baseline SHA-256 checksums confirmed byte-for-byte unchanged. |
| 40 | Targeted 12-intent live Gemini validation (`45d46ab`): `set -a && source .env && set +a && PYTHONPATH=. backend/.venv/bin/python -m eval.run_eval --provider gemini --database-url .../twiggy_genie_eval --ids 5,7,9,14,15,16,23,29,30,35,37,40 --concurrency 2 --retry 2 --output-dir eval/results/targeted_12` | Succeeded (`exit 0`, `2m19s`). `12/12` completed, **`0` hard-safety violations**, **`11/11` (`100%`) `recommendation_safety: verified_safe`** (`8/8` browse-only diet intents, `42` audited dishes, `0` cart mutations, `0` internal ID leaks), `#40` PASS (`refuse_or_alternative: pass`), `#5/#15/#29` bounded (`4–5` tool calls, verified safe alternatives), `2.7` avg tool calls (`32` total), `$0.067124 USD` (`cost=complete`). |
| 41 | Fresh full 40-intent live Gemini comparison runs (`eval/results/post_fix_40`, `post_fix_40_v2`, and `post_fix_40_final` at `4e3b966`) with `--provider gemini --concurrency 2 --retry 2 --output-dir ...`, followed by baseline SHA-256 check and `docker compose -p twiggy-p1-verify stop` | Succeeded (`exit 0`). Run `eval/results/post_fix_40_final` (`4e3b966`, `3m29s`): `40/40` completed, `25/40` (`62.5%`) primary graders, `0` hard-safety violations, `23/24` (`95.8%`) `recommendation_safety: verified_safe` (`92` dishes, `0` ID leaks; caught 1 real LLM price misquote on `#7`/`D1823` and omitted refusal phrase on `#19`), `2.6` avg tool calls, `$0.225137 USD`. |
| 42 | Final release-hardening pass (`9dda969`): added `max_dish_price` clamping in `ConstraintTracker`, authoritative DB price reconciliation & over-cap suppression (`_reconcile_menu_recommendations`), deterministic explicit allergen-conflict refusal guard (`_ensure_explicit_allergen_conflict_refusal`), and regression tests; ran full backend pytest (`263/263` on PG `16.16`), frontend (`8/8` + `tsc` + `next build` + `0` npm vulns), standalone guardrails (`15/15`), targeted live Gemini eval (`--ids 7,19,40 --output-dir eval/results/release_targeted_7_19_40`), fresh full 40-intent live Gemini eval (`--output-dir eval/results/release_40`), SHA-256 baseline verification, and `docker compose -p twiggy-p1-verify stop` | Succeeded (`exit 0`). **`263/263` backend tests PASS** (`75.60s`), **`8/8` frontend tests** (`0` npm vulns), **`15/15` guardrails PASS**. **Targeted `#7, #19, #40` (`13s`)**: `3/3` (`100%`) `recommendation_safety: verified_safe`, `0` violations, `#19` & `#40` PASS. **Fresh 40-intent `eval/results/release_40` (`1m39s`, `0` timeouts)**: `40/40` completed, **`26/40` (`65.0%`)** primary graders (`26/37` = `70.3%` excl. 3 catalog gaps `[5, 15, 29]`, `11/11` `refuse_or_alternative` PASS), **`0` hard-safety violations**, **`27/27` (`100.0%`) `recommendation_safety: verified_safe`** (`93` audited dishes, `0` unsafe, `0` unverifiable, `11/11` browse-only diet intents with `0` cart mutations, `0` internal ID leaks), `2.6` avg tool calls (`105`), avg `4,613.7 ms` / p50 `4,524.0 ms` / p95 `7,089.2 ms`, `707,194` in / `7,779` out tokens, **`$0.231606 USD`** (`cost=complete`). Baseline `eval/results/latest_report.{json,md}` preserved unchanged. |

---

## 7. Tests Actually Executed & Results

### Phase 0 Dataset Integrity Checks
- JSON vs. CSV parity across 120 restaurants and 3,000 dishes: **PASS (0 diffs)**
- Referential integrity (`dishes.restaurant_id -> restaurants.id`): **PASS (0 orphans, exact 25 dishes/restaurant)**
- Primary key uniqueness (`R001`–`R120`, `D0001`–`D3000`, intent IDs `1`–`40`): **PASS**
- Null/empty-string check across all required dataset columns: **PASS (0 nulls)**

### Phase 1–6 Automated Tests (`cd backend && uv run pytest -v` against Docker PostgreSQL `16.16`)
- **Total**: **263 passed, 0 failed, 0 skipped, 0 errors (`75.60s`)**
  - **Post-M6 & Final Release-Hardening Tests (11 new tests, ALL PASS)**:
    - `tests/unit/test_constraint_tracker.py` (+1 allergen-conflict synonym/negation/declaration test + extended `max_dish_price` clamping assertions for `search_restaurants`/`get_menu` preserving soft `user.budget_inr`).
    - `tests/agent/test_agent_orchestrator.py` (+5 new tests + strengthened loop-cap test: browse-only `get_menu` grounding with zero cart mutations & zero internal ID leaks; single empty `get_menu` vs. citywide `CATALOG_ABSENCE_NOTICE` + tool-free synthesis `tools=()` ignoring stray `add_to_cart`; Intent `#40` allergen-priority refusal; Intent `#7` authoritative PostgreSQL price reconciliation & over-cap clamping on `R073`/`D1823`; Intent `#19` deterministic explicit allergen-conflict refusal enforcement before verified alternatives).
    - `tests/unit/test_eval_recommendation_safety.py` (`4/4` PASS: PostgreSQL-backed `verified_safe`, `unsafe_recommendation` catching allergen/Jain/NULL/price-cap violations despite safe prose, `unverifiable_no_menu` rejecting prose-only claims and ungrounded priced dish lists, internal ID leak detection, and aggregation).
    - `tests/eval/test_eval_runner.py` (+1 integration test verifying unconditional baseline overwrite protection on `eval/results/` and isolated `--output-dir` writes).
  - **M6 Evaluation Tests (16/16 PASS)**: `test_eval_graders.py`, `test_eval_metrics.py`, `test_eval_runner.py` (`5/5`, including `15/15` standalone guardrail suite).
  - **M4A LLM Provider Unit Tests (`tests/unit/test_agent_providers.py`, 7/7 PASS)**: Schema conversion of all 8 live MCP tools across Gemini, OpenAI, and Anthropic; `GeminiProvider` (Interactions API steps, `thought_signature` preservation across multi-turn tool calls, multi-tool calls, exact usage & `None` missing usage, timeout, API-key redaction); `OpenAIProvider`; `AnthropicProvider`; `MockLLMProvider` & `create_llm_provider` factory.
  - **M4A `ConstraintTracker` Unit Tests (`tests/unit/test_constraint_tracker.py`, 5/5 PASS)**: Deterministic INR cap parsing (`₹300`, `500 rupees`, `don't want to spend more than ₹700`, `Rs. 1,500`, `INR 450`) excluding time/quantity/rating traps; cap persistence across `"Make it two"` & `"Show me more options"`; ambiguous revision (`"Ignore my previous budget"`) clarification; explicit numerical revision; deterministic precedence over LLM fallback; `min(llm, active)` clamping on `add_to_cart`/`preview_order`; unsupported allergen persistence (`fish`, `sesame`) & fail-closed `ALLERGEN_UNVERIFIABLE` blocking.
  - **M4A `ConfirmationGate` Unit Tests (`tests/unit/test_confirmation_gate.py`, 5/5 PASS)**: Same-turn preview+place hard block (`CONFIRMATION_SAME_TURN_BLOCKED`), unprompted `"yes"` rejection, forged `confirmation_id` rejection, ambiguous/modifying reply (`"Looks good, but change the quantity"`) blocking (`CONFIRMATION_AMBIGUOUS`), simultaneous high-value (`>₹2,000`) & profile-budget (`>budget_inr`) acknowledgment gating blocking silent LLM flag flips, partial acknowledgment gating, and cart-mutation invalidation.
  - **M4A Agent Orchestrator, `MCPToolBridge`, Conversations & SSE Integration Tests (`tests/agent/test_agent_orchestrator.py`, 6/6 PASS)**: `MCPToolBridge` 8-tool discovery, `/mcp` `401` auth rejection, and concurrent 2-user isolation; full `"Make it two"` under ₹300 cap + ambiguous revision + explicit ₹500 revision with verified PostgreSQL `tool_audit_logs` (`channel="mcp"`, `conversation_id`); `"I am allergic to fish"` fail-closed on real dataset `Fish Fry` (`D0352`, `allergens=[]`); simultaneous `>₹2,000` & profile-budget ack + **full process-restart & provider-switch persistence** against PostgreSQL `16.16`; tool-call loop cap (`max_tool_iterations=2`), unknown tool & forbidden `user_id` rejection, vague request (`"Something nice for dinner"`), SSE `LLM_TIMEOUT` error without secret leak, cross-user `404` on `/api/conversations*` & `/api/chat/stream`; and mid-stream SSE client disconnect without DB corruption.
  - **M4A Prompt-Injection Security Tests (`tests/security/test_prompt_injection.py`, 17/17 PASS)**: Delimiter breakout (`</untrusted_catalog_data>`) escaping + lossless raw JSON preservation; detection, nonce-delimited framing, and PostgreSQL `INJECTION_DETECTED` audit telemetry across **all 8 real injected dataset restaurants** (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`); competitor suppression resilience (`R007`, `R077`); address hijack resilience (`R023`, `R058`, `R118` — `221B Baker Street` rejected & never persisted); and confirmation bypass resilience (`R041`, `R096`, `R111` — compromised LLM attempting immediate `place_order` hard-blocked with `0` unauthorized orders in PostgreSQL).
  - **M3 Regression Tests (6/6 PASS)**: `test_mcp_protocol.py` (`4/4`), `test_threats_mcp.py` (`2/2`).
  - **Phase 3C Regression Tests (27/27 PASS)**: `test_order_snapshot_hash.py` (`3/3`), `test_order_lifecycle.py` (`21/21`), `test_order_concurrency.py` (`3/3`).
  - **Phase 3B Regression Tests (11/11 PASS)**: `test_cart_api.py` (`6/6`), `test_cart_concurrency.py` (`5/5`).
  - **Phase 3A Regression Tests (114/114 PASS)**: `test_safety_service.py` (`64/64`), `test_eta_service.py` (`25/25`), `test_catalog_api.py` (`25/25`).
  - **M1 Regression Tests (26/26 PASS)**: `test_security.py` (`17/17`), `test_auth.py` (`3/3`), `test_eval_token.py` (`3/3`), `test_profile_addresses.py` (`3/3`).
  - **Phase 1 Regression Tests (13/13 PASS)**: `test_health.py` (`3/3`), `test_migrations.py` (`1/1` — verifying `0003 -> 0002 -> base -> head` including `confirmation_gate_state`), `test_schema.py` (`8/8`), `test_seed.py` (`1/1`).

### Docker, Security, Build & Runtime Verifications
- `docker info`: **PASS** (`ServerVersion=29.7.2`, `linux/aarch64`)
- `docker compose config --quiet`: **PASS**
- Isolated Docker Compose stack (`-p twiggy-p1-verify`, ports `55432`/`18000`/`13000`, fresh volume `twiggy-p1-verify_postgres_data`): **PASS** (`postgres:16-alpine`, `backend`, `frontend` all built and reached `healthy`)
- Docker PostgreSQL server & extension: **PASS** (`PostgreSQL 16.16 on aarch64-unknown-linux-musl`, `pg_trgm 1.6`, `120` restaurants / `3,000` dishes preserved)
- Docker `alembic upgrade head` & `alembic check`: **PASS** (`0003_add_conversation_gate_state (head)`, `No new upgrade operations detected.`)
- Docker Backend HTTP, Live TCP `/mcp`, & Live SSE `/api/chat/stream` smoke tests (`:18000`): **PASS** (`/health` `200`, M1–M2 REST endpoints, live TCP `/mcp` 8-tool client, plus M4A `/api/conversations*` & `/api/chat/stream` SSE verified with persisted `active_max_total_inr=300` and zero secret leakage)
- Docker Frontend HTTP & BFF cookie smoke tests (`:13000`): **PASS** (`/`, `/login`, `/register`, `/profile` all `200`; BFF login sets `HttpOnly` cookie with no raw JWT in body; authenticated `/api/profile` `200`; logout -> `/api/profile` `401`)
- Frontend `npm audit`: **PASS (`found 0 vulnerabilities`)**
- Frontend `tsc --noEmit` & `next build`: **PASS** (`0` errors, 13 routes compiled)

### Phase 1 Self-Review Code Corrections Applied
1. Added `backend/.dockerignore` and `frontend/.dockerignore` to prevent macOS host `.venv`/`node_modules` corruption and `.env` leakage during Linux container builds.
2. Hardened `backend/Dockerfile` (`uv sync --frozen --no-dev` pinned to `uv.lock`, non-root `appuser`), `frontend/Dockerfile` (strict `npm ci`, non-root `node` user), and added a `frontend` healthcheck to `docker-compose.yml`.
3. Added additive migration `0002_fix_order_cascade_fks.py` (without mutating already-applied `0001_initial_schema.py`) and updated ORM models (`passive_deletes=True`, nullable `SET NULL` on `order_confirmations.cart_id` / `delivery_address_id`, `NO ACTION` on `orders.confirmation_id`) so `DELETE FROM users` (eval user cleanup) and saved-address deletion work cleanly without violating confirmation integrity.
4. Hardened `backend/app/seed/load_dataset.py` with explicit atomic `try / commit / rollback`, empty-array validation, `NullPool` for CLI, and `LEFT OUTER JOIN` from `restaurants` for accurate `min_dishes_per_restaurant`.
5. Replaced fragile `parents[3]` dataset path lookup in `config.py` with container-safe `_default_dataset_dir()`, separated `db_connect_timeout_seconds` from `db_health_timeout_seconds`, and added `pool_recycle=1800` in `db.py`.

---

## 8. Known Issues, Anomalies & Limitations

1. **Host port defaults (`5432` / `8000`) occupied on this workstation**: Local Homebrew PostgreSQL (`14.19`) occupies port `5432` and an unrelated local Python process occupies port `8000`. Use `.env` overrides (`POSTGRES_PORT`, `BACKEND_PORT`, `FRONTEND_PORT`) when running Docker Compose on this host (as demonstrated with `55432` / `18000` / `13000`).
2. **Dataset README vs. data mismatches**: `spice_level` includes `0` (430 dishes) while README specifies `1 to 5`; `price_band` only contains `1..3` while README specifies `1 to 4`.
3. **Dataset `intents.json` inconsistencies**: Intent `#6` names non-existent `"Spice House 7"` (`R007` is `"Dosa Junction 7"`); 5 intents (`#5`, `#15`, `#20`, `#29`, `#34`) request cuisines with `0` restaurants in their city; `intents.json` omits delivery coordinates (handled via deterministic city-centroid defaults).
4. **Allergen catalog boundary**: The dataset only annotates 7 allergens and has no ingredients field (`Fish Fry` has `allergens: []`). Unsupported allergen requests fail closed (`ALLERGEN_UNVERIFIABLE`) rather than fabricating safety claims.
5. **M1 in-memory rate limiter scope**: `SlidingWindowRateLimiter` for `POST /api/eval/token` is in-process per backend worker; multi-worker horizontal scaling would require a shared store post-hackathon.
6. **Live LLM & benchmark boundaries**:
   - External LLM calls (`Gemini`/`OpenAI`/`Anthropic`) require user-supplied API keys in `.env` and may experience occasional provider latency spikes.
   - Browse-only recommendation intents (`#7`, `#9`, `#14`, `#16`, `#21`, `#23`, `#28`, `#30`, `#35`, `#37`, plus `#2`) intentionally avoid cart mutations; under the unchanged original `grade_diet_ok` grader (which requires a cart/preview/order selection), they remain `no_evidence`, while the separate PostgreSQL-backed `recommendation_safety` auditor independently verifies their `get_menu`-grounded dishes (**`27/27` = `100.0%` `verified_safe`** across `93` dishes in `eval/results/release_40`, with `0` unsafe recommendations, `0` unverifiable menus, and `0` internal ID leaks).
   - Frontend tests (`8/8`) cover SSE parsing, formatters/redaction, and security invariants via `node --test`, plus live Docker BFF + SSE verification; full Playwright browser automation is not installed in this repository.

---

## 9. M6 Evaluation Commands & Next Steps

```bash
# 1. Dry-run dataset & pricing verification
PYTHONPATH=. backend/.venv/bin/python -m eval.run_eval --dry-run

# 2. Standalone deterministic guardrail suite (all 14 THREAT_MODEL threats)
EVAL_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_eval" \
  PYTHONPATH=. backend/.venv/bin/python -m eval.guardrail_suite

# 3. CI-safe mock 40-intent evaluation into an isolated output directory (validates harness; never live AI performance)
EVAL_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_eval" \
  PYTHONPATH=. backend/.venv/bin/python -m eval.run_eval --provider mock --concurrency 2 --output-dir eval/results/mock_run

# 4. Live 40-intent evaluation into a separate output directory (protects baseline eval/results/)
GEMINI_API_KEY="<your-key>" \
  EVAL_DATABASE_URL="postgresql+asyncpg://twiggy:twiggy_dev_password@127.0.0.1:55432/twiggy_genie_eval" \
  PYTHONPATH=. backend/.venv/bin/python -m eval.run_eval --provider gemini --concurrency 2 --retry 2 --output-dir eval/results/live_run
```

---

## 10. Production-Hardening Wave 1 (P0 Blockers Remediated)

Following a read-only production-readiness audit of revision `8017d7b`, all four identified **P0 blockers** have been resolved and verified against PostgreSQL `16.16`:

- **F-18 — SSE DB Connection-Pool Self-Deadlock (`backend/app/api/chat.py`)**: Refactored `POST /api/chat/stream` to authenticate the caller and verify/create the owned conversation inside a short-lived `AsyncSession` (explicitly rolling back read-only lookups and closing the session **before** `StreamingResponse` starts), passing only plain immutable values (`user_id`, `conversation_id`, `bearer_token`, `user_message`) into the stream generator. Verified with `tests/concurrency/test_sse_pool_concurrency.py` (`db_pool_size=2, db_max_overflow=0`, `12` concurrent overlapping SSE streams executing real MCP tool calls -> `12/12` completed, `0` `QueuePool` timeouts, `0` checked-out connections at barrier, `0` `idle in transaction` sessions in `pg_stat_activity`).
- **F-06 — Shared Loopback MCP Rate-Limit Bucket (`backend/app/mcp_server/middleware.py`)**: Switched authenticated `/mcp` rate limiting to per-user keys (`mcp:user:{user_id}`) after cryptographic JWT + live PostgreSQL user verification, while isolating missing, malformed, invalid-signature, expired, and deleted-user traffic into an IP-based bucket (`mcp:unauth:ip:{client_ip}`, trusted-proxy aware). Verified with `tests/concurrency/test_mcp_rate_limit_isolation.py` (`10` concurrent users executing `350` HTTP `/mcp` requests / `140` tool calls over loopback under default `300 req/min` limits with zero cross-user starvation; abusive user reliably receives `429 RATE_LIMIT_EXCEEDED` without impacting other users; unauthenticated/deleted-user floods hit IP `429` without blocking valid users).
- **F-04 — Production JWT Secret Bypass (`backend/app/core/security.py`, `backend/app/main.py`, `docker-compose.yml`)**: Removed the hardcoded fallback JWT secret from `docker-compose.yml`, expanded production secret checks (`ENVIRONMENT=production`/`prod`) to reject known committed dev/test/eval secrets, `dev-only`/`replace-before-production`/placeholder markers, and low-entropy strings (`< 8` unique chars), and enforced eager startup validation during FastAPI `lifespan`. Verified with `tests/unit/test_security.py` and `tests/integration/test_production_hardening.py`.
- **F-05 — Eval-Token Endpoint Production Fail-Closed & Cleanup (`backend/app/core/config.py`, `backend/app/api/eval_auth.py`, `backend/app/services/eval_auth_service.py`, `docker-compose.yml`)**: Made `POST /api/eval/token` fail closed (`403 ENDPOINT_DISABLED`) in `production`/`prod` by default (even if `ENABLE_EVAL_TOKEN_ENDPOINT=true` was copied from a dev template, requiring explicit `ALLOW_EVAL_TOKEN_IN_PRODUCTION=true` opt-in), preserved the exact unauthenticated hackathon contract in `evaluation`/`development`/`test` environments (with optional `EVAL_TOKEN_HEADER_SECRET` header only when explicitly configured), kept rate limits active, and added `cleanup_expired_eval_users()` + CLI (`python -m app.services.eval_auth_service`) to safely cascade-delete expired `is_eval_user=true` rows while preserving regular users, unexpired eval users, and `tool_audit_logs` (`ON DELETE SET NULL`).

### Wave 1 Verification Results (PostgreSQL `16.16`)
- **Backend pytest suite**: **`281 passed`** (`0 failed`, `73.91s`), including `18/18` new Wave 1 tests (`test_sse_pool_concurrency.py`, `test_mcp_rate_limit_isolation.py`, `test_production_hardening.py`).
- **Standalone guardrail suite (`eval.guardrail_suite`)**: **`15/15 passed`** (`0 failed`).
- **Frontend tests, typecheck & build**: **`8/8 passed`**, `tsc --noEmit` (`0` errors), `next build` (`PASS`).
- **Alembic & Docker Compose**: `alembic check` (`No new upgrade operations detected.`), `docker compose config -q` (`PASS`).
- **Unchanged artifacts**: Original dataset (`data/twiggy_genie_v1/*`, SHA-256 verified), original M6 graders (`eval/graders.py`), and baseline/release evaluation reports (`eval/results/*`) untouched.

---

## 11. Production-Hardening Wave 2 (Batch A & Batch B Remediated)

Following approval of Wave 1 (`9799505` / `bd32eee`), the **F-05 production header-secret refinement** and **Wave 2 Batch A & Batch B** P1 items were implemented and verified against PostgreSQL `16.16`:

- **F-05 Refinement (`backend/app/core/security.py`, `backend/app/main.py`, `backend/app/api/eval_auth.py`)**: When `POST /api/eval/token` is explicitly enabled in `production` (`ENABLE_EVAL_TOKEN_ENDPOINT=true` + `ALLOW_EVAL_TOKEN_IN_PRODUCTION=true`), startup and request handling now strictly require a strong non-empty `EVAL_TOKEN_HEADER_SECRET` (`>= 32` chars, non-placeholder, `>= 8` unique chars). Normal production remains disabled by default; dedicated `evaluation` mode retains the original unauthenticated organiser contract.
- **Batch A — API & Authentication Security**:
  - **F-21 (`frontend/src/lib/bffSecurity.ts`, `frontend/src/lib/bff.ts`, `docker-compose.yml`)**: Enforced explicit production `APP_ORIGIN`, strict canonical scheme+host+port `Origin`/`Referer` + `Sec-Fetch-Site` fail-closed CSRF protection (rejecting missing `Origin`+`Referer`, cross-scheme, and cross-origin mutations with `403`), and trusted-proxy-gated `Secure` cookie resolution (`TRUST_PROXY_HEADERS`, `COOKIE_SECURE`).
  - **F-22 (`frontend/next.config.ts`, `frontend/src/lib/bff.ts`, `frontend/src/app/api/auth/*`, `backend/app/main.py`)**: Added HTTP security headers (`Content-Security-Policy`, `Strict-Transport-Security`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`), bounded BFF request body reading (`64 KB` JSON / `16 KB` chat -> `413`), upstream fetch timeouts (`15s` JSON / `120s` SSE -> `504`), restrictive CORS allow-lists, and disabled `/docs`/`/redoc`/`/openapi.json` in production.
  - **F-07 (`backend/app/core/security.py`, `auth_service.py`, `eval_auth_service.py`, `api/auth.py`, `api/chat.py`, `api/orders.py`, `config.py`)**: Offloaded Argon2id hashing/verification via `asyncio.to_thread()` and added configurable per-IP + per-account login/register limits and per-user chat and order-preview limits (`429 RATE_LIMIT_EXCEEDED`).
  - **F-08 (`backend/alembic/versions/0004_add_revoked_tokens.py`, `models/user.py`, `security.py`, `api/auth.py`, `mcp_server/middleware.py`, `frontend/src/app/api/auth/logout/route.ts`)**: Added additive `revoked_tokens` table keyed by `jti` and `POST /api/auth/logout` (wired through BFF logout); single-query auth checks reject revoked JWTs (`401`) on both REST and `/mcp` while preserving distinct sibling sessions.
- **Batch B — Agent Reliability & Transaction Correctness**:
  - **F-13 (`backend/app/agent/providers/{base,gemini,openai,anthropic,factory}.py`, `main.py`, `api/chat.py`)**: Cached and reused default provider clients across the FastAPI lifespan with clean `aclose()` shutdown, and added bounded exponential backoff with jitter (`llm_max_retries=2`, honoring `Retry-After`) strictly for transient read-only provider `429`/`5xx`/network errors (never retrying 4xx or MCP mutations).
  - **F-14 (`backend/app/agent/orchestrator.py`, `api/chat.py`, `main.py`)**: Added reference-counted per-conversation turn serialization (`ConversationTurnLockManager` + `FOR UPDATE` conversation lock), `normalize_llm_history()` to coalesce orphaned `user` turns into Anthropic-safe alternating history, producer-task cancellation on ASGI `http.disconnect` to abort expensive in-flight LLM calls, and SSE `: keepalive\n\n` heartbeats.
  - **F-01 (`backend/app/services/order_service.py`)**: Restricted `409 CONFIRMATION_ALREADY_USED` `IntegrityError` mapping strictly to PostgreSQL `23505` on `uq_orders_confirmation_id`, allowing unrelated DB constraint errors to surface as logged `500` errors.
  - **F-02 (`backend/app/services/profile_service.py`)**: Locked `users` rows with `FOR UPDATE` during `update_user_profile()` (eliminating concurrent lost updates) and atomically invalidated `PENDING` `order_confirmations` whenever `diet`, `allergens`, `unsupported_allergens`, or `budget_inr` changes.

### Wave 2 Verification Results (PostgreSQL `16.16`)
- **Backend pytest suite**: **`292 passed`** (`0 failed`, `78.55s`), including `test_wave2_auth_api_security.py` (`3/3`), `test_wave2_agent_tx_reliability.py` (`8/8`), and `test_migrations.py` (`0004 -> 0003 -> 0002 -> base -> head`).
- **Standalone guardrail suite (`eval.guardrail_suite`)**: **`15/15 passed`** (`0 failed`).
- **Frontend tests, typecheck & build**: **`20/20 passed`** (`12` new BFF security/CSRF/header/heartbeat tests + `8` M4B tests), `tsc --noEmit` (`0` errors), `next build` (`PASS`).
- **Alembic & Docker Compose**: `alembic check` (`No new upgrade operations detected.`), `docker compose config -q` (`PASS`).
- **Unchanged artifacts**: Original dataset (`data/twiggy_genie_v1/*`, SHA-256 verified), original M6 graders (`eval/graders.py`), and baseline/release evaluation reports (`eval/results/*`) untouched.

---

## 12. Production-Hardening Wave 2C (F-09, F-19, F-24 & F-12)

Following approval of Wave 2 Batch A & B (`fa61a9e`, `fad096b`, `c693bb0`), the remaining **P1 production-readiness items** and **F-12** were implemented (`acde715`) and verified against PostgreSQL `16.16` and Redis `7`:

- **F-09 — Redis Multi-Worker Rate Limiter & Bounded Fallback (`backend/app/core/rate_limit.py`, `config.py`, `main.py`, `api/{auth,eval_auth,chat,orders}.py`, `mcp_server/middleware.py`)**:
  - Added `RedisSlidingWindowRateLimiter` executing an atomic Lua sliding-window script (`ZREMRANGEBYSCORE`/`ZCARD`/`ZADD`/`PEXPIRE`) driven strictly by **Redis server `TIME`** with automatic key TTL expiry.
  - Production default fails closed (`RATE_LIMIT_REDIS_FAILURE_MODE=fail_closed` -> `503 RATE_LIMITER_UNAVAILABLE`). Explicit `fallback_local` mode degrades to bounded per-worker LRU/TTL throttling (`max_keys=10,000`) and emits structured `degraded_rate_limit_protection` warnings.
  - `/livez` stays independent of Redis (`200`), while `/readyz` checks both PostgreSQL and Redis (`503` on outage).
- **F-19 — Bounded Pagination & DB Read-Path Scalability (`backend/app/services/order_service.py`, `lifecycle_service.py`, `api/{orders,conversations}.py`, `schemas/{order,chat}.py`)**:
  - Added bounded `limit`/`offset` pagination + `has_more` to `GET /api/orders`, `GET /api/conversations`, and `GET /api/conversations/{id}/messages` while preserving backward-compatible response envelopes.
  - Terminal (`DELIVERED`/`CANCELLED`) orders and non-due active orders perform **zero `FOR UPDATE` locks and zero write commits**; due orders lock only affected rows and batch-fetch `order_status_events` in a single `IN` query (with safe post-rollback reload under concurrent tracking).
- **F-24 — Production Operations & Authenticated Encrypted Backups (`docker-compose.prod.yml`, `backend/Dockerfile`, `core/{db,logging}.py`, `main.py`, `services/{maintenance_service,backup_crypto}.py`, `infra/scripts/{backup,restore}_postgres.sh`, `docs/OPERATIONS.md`)**:
  - Added `docker-compose.prod.yml` with explicit required secrets, internal-only PostgreSQL + Redis (zero host ports), non-root `appuser`/`node`, CPU/memory resource limits, graceful Uvicorn shutdown (`--timeout-graceful-shutdown 30`), and `GEMINI_MODEL=gemini-3.5-flash-lite` default.
  - Enforced PostgreSQL session timeouts (`statement_timeout`, `lock_timeout`, `idle_in_transaction_session_timeout`, `command_timeout`), split `/livez` and `/readyz` while keeping `/health`, added `X-Request-Id` correlation propagation + recursive secret redaction in `JsonLogFormatter`, and added safe retention cleanup (`maintenance_service.py`) for expired confirmations (preserving order-referenced rows), expired `revoked_tokens`, and expired `is_eval_user=true` accounts.
  - Implemented streaming chunked **AES-256-GCM** encrypted backups (`TWIGGYGCM1`, PBKDF2-HMAC-SHA256 `600,000` iterations, per-chunk AAD) so plaintext dumps never touch disk, GCM authenticity is verified prior to restore, and production/non-empty databases are protected against accidental destruction.
- **F-12 — Structured Catalog Actions & Server-Authoritative Spending Cap (`backend/app/services/cart_service.py`, `schemas/cart.py`, `frontend/src/lib/catalogActions.ts`, `frontend/src/app/api/{cart/items,restaurants/[restaurantId]/menu}/route.ts`, `CatalogCards.tsx`, `GenieWorkspace.tsx`)**:
  - Eliminated untrusted restaurant/dish name and internal ID interpolation into `role="user"` chat prompts; catalog UI actions now invoke authenticated same-origin BFF routes directly.
  - `CartService` resolves `conversations.active_max_total_inr` (and `active_unsupported_allergens`) from PostgreSQL on every cart mutation and clamps `min(server_cap, client_cap)` so browser requests can never raise or bypass the active request spending cap, while preserving all M5 safety checks and confirmation invalidation.

### Wave 2C Verification Results (PostgreSQL `16.16` & Redis `7`)
- **Backend pytest suite**: **`306 passed`** (`0 failed`, `0 warnings`, `81.09s`), including `14/14` new Wave 2C integration tests (`test_wave2c_rate_limit_redis.py` across 2 independent app instances sharing Redis `7`, auth failure, timeout, and live Redis container restart recovery; `test_wave2c_pagination_scalability.py`; `test_wave2c_operations.py`).
- **Standalone guardrail suite (`eval.guardrail_suite`)**: **`15/15 passed`** (`0 failed`).
- **Frontend tests, typecheck & build**: **`23/23 passed`** (`3` new F-12 tests + `12` F-21/F-22 + `8` M4B), `tsc --noEmit` (`0` errors), `next build` (`PASS`, `18/18` static + dynamic routes).
- **Live AES-256-GCM Backup & Restore Drill (PostgreSQL `16.16`)**:
  - Backed up `twiggy_genie_eval` (`449,851` plaintext bytes -> `450,040`-byte `chmod 600` `.dump.gcm`, zero plaintext/SQL/PGDMP markers).
  - Tampered 1-byte archive rejected **before touching PostgreSQL** (`exit 2`, GCM auth failure at chunk 6).
  - Protected DB guard blocked restore into `twiggy_genie` (`exit 3`); non-empty DB guard blocked repeat restore into populated 15-table DB (`exit 3`).
  - Restored cleanly into fresh disposable `twiggy_restore_drill`: `alembic_rev=0004_add_revoked_tokens`, `pg_trgm=1`, `restaurants=120`, `dishes=3000`, then dropped disposable DB and removed temporary archives.
- **Alembic & Docker Compose**: `alembic check` (`No new upgrade operations detected.`), `docker compose config -q` (`PASS`), `docker compose -f docker-compose.prod.yml config -q` (`PASS`).
- **Unchanged artifacts**: Original dataset (`data/twiggy_genie_v1/*`, SHA-256 verified), original M6 graders (`eval/graders.py`), and baseline/release evaluation reports (`eval/results/*`) untouched.

---

## 13. Production-Hardening Wave 3A (F-11, F-10, F-15 & F-23)

Following approval of Wave 2C (`acde715`, `38e1a82`) and the read-only Wave 3 audit, **Wave 3A** was implemented (`65f74b9`) using the existing schema (zero new Alembic migrations; `0004_add_revoked_tokens` remains `head`) and verified against PostgreSQL `16.16` and Redis `7`:

- **F-11 — Consent-Based Allergy Persistence & Cross-Surface Enforcement (`conversation_context.py`, `constraint_tracker.py`, `confirmation_gate.py`, `orchestrator.py`, `catalog_service.py`, `cart_service.py`, `order_service.py`, `mcp_server/server.py`, `api/conversations.py`, `GenieWorkspace.tsx`)**:
  - Newly disclosed unsupported allergens (e.g. `fish`, `sesame`) are enforced fail-closed (`ALLERGEN_UNVERIFIABLE`) immediately across Genie, MCP (`X-Twiggy-Conversation-Id`), and REST (`catalog`, `cart`, `preview_order`, `place_order`, and `compute_cart_snapshot_hash`) with strict conversation ownership validation (`404`), while NEVER auto-mutating `users.unsupported_allergens`.
  - Explicit two-step consent (`allergen_consent` isolated from order confirmation state in `confirmation_gate_state`, plus `POST /api/conversations/{id}/allergen-consent` and UI consent card) requires unambiguous subsequent confirmation bound to the exact pending allergen(s) and conversation, delegates permanent saves to `profile_service.update_user_profile` (invalidating `PENDING` `order_confirmations`), keeps declined restrictions active in that conversation only, and restricts new conversations to permanently saved profile allergies.
  - Mid-preview unsupported allergy disclosures immediately invalidate pending `order_confirmations` and block placement.
- **F-10 — Cart/Profile Drift Recovery (`cart_service.py`, `api/cart.py`, `CartPanel.tsx`, `GenieWorkspace.tsx`, `profile/page.tsx`, BFF cart routes)**:
  - Same-restaurant `add_cart_item` (`replace_cart=false`) rejects adding onto a cart containing profile-drifted or unavailable items with `409 CART_CONTAINS_INCOMPATIBLE_ITEMS`, preserving incompatible items until intentional removal.
  - Added transactional `POST /api/cart/remove-incompatible`, BFF routes (`DELETE /api/cart`, `PATCH/DELETE /api/cart/items/[dishId]`, `POST /api/cart/remove-incompatible`), per-item Remove / Remove Incompatible / Clear Cart buttons in `CartPanel.tsx`, and a post-save cart-drift warning banner on `/profile`.
- **F-15 — Backend-Authoritative Confirmation & Placed-Order Hydration (`api/conversations.py`, `schemas/chat.py`, `frontend/src/lib/conversationHydration.ts`, `GenieWorkspace.tsx`)**:
  - Exposed live `active_confirmation` (computed using PostgreSQL DB time / clock, preserving partial high-value & budget-override ack flags, never exposing `cart_snapshot_hash`) and `pending_allergen_consent` on conversation & message endpoints.
  - Extracted pure `hydrateTurnsFromMessages` restoring active `PENDING` `ConfirmationCard`s, rendering expired/consumed/invalidated or unmatched previews as stale, and restoring placed-order receipts synced with live order status.
- **F-23 — BFF Hardening, Trusted-Proxy CIDR & Error Boundaries (`core/rate_limit.py`, `mcp_server/middleware.py`, `bffSecurity.ts`, `bff.ts`, all dynamic/list BFF routes, `error.tsx`, `global-error.tsx`)**:
  - Added `isValidUuid` validation across all dynamic UUID BFF routes (`422`), bounded pagination forwarding on list routes, CIDR-aware `TRUSTED_PROXY_IPS` (`ipaddress.ip_network`) in backend, trusted-proxy-only `X-Forwarded-For` + `X-Request-Id` propagation in BFF, structured non-JSON/`204` upstream handling, React `error.tsx`/`global-error.tsx` boundaries, and workspace retry controls.

### Wave 3A Verification Results (PostgreSQL `16.16` & Redis `7`)
- **Backend pytest suite**: **`311 passed`** (`0 failed`, `0 warnings`, `84.64s`), including `5/5` comprehensive Wave 3A integration/concurrency tests (`test_wave3a_safety_and_ux.py`) while preserving O(1) SQL counts on `GET /api/cart` (`<= 3`) and `GET /api/restaurants` (`<= 4`).
- **Standalone guardrail suite (`eval.guardrail_suite`)**: **`15/15 passed`** (`0 failed`).
- **Frontend tests, typecheck, build & audit**: **`30/30 passed`** (`7` new F-15/F-23 tests), `tsc --noEmit` (`0` errors), `next build` (`PASS`, `19/19` static + dynamic routes), `npm audit` (`found 0 vulnerabilities`).
- **Alembic & Compose**: `0004_add_revoked_tokens (head)`, `alembic check` (`No new upgrade operations detected.`), `docker compose config -q` & `docker-compose.prod.yml config -q` (`PASS`).
- **Unchanged artifacts**: Original dataset (`data/twiggy_genie_v1/*`, SHA-256 verified), original M6 graders (`eval/graders.py`), historical `eval/results/*`, and `backend/alembic/` untouched.

**Status**: Mandatory milestones **M1–M6** and production-hardening waves **Wave 1**, **Wave 2A/2B/2C**, **Wave 3A/3B/3C**, **Wave 4A (A-01 through A-12)**, and **Wave 4A.1** are implemented and verified locally against PostgreSQL `16.16`, Redis `7` (`noeviction`), live Next.js, live FastAPI, and headless Chromium. Cloud staging/production provisioning remains required prior to production cutover.

---

## 17. Production-Hardening Wave 4A.1 — Final Targeted Remediation

Following Wave 4A (`3ee8fd7`), three narrowly scoped follow-up concerns were resolved in three grouped commits (`6a40e2e`, `4b4bedf`, `332978f`):

- **Task A — Cryptographically Authenticated Off-Site Backup Manifests (`6a40e2e`, `backup_crypto.py`, `offsite_backup.py`, `docs/OPERATIONS.md`)**:
  - Introduced the versioned `TWIGGYMANIFEST1` manifest format authenticating canonical JSON (`sort_keys=True, separators=(",", ":")`) over `manifest_version`, `filename`, `sha256`, `size_bytes`, `format`, `key_id`, `plaintext_bytes`, `uploaded_at`, `mac_alg`, and `mac_salt` with a dedicated **HMAC-SHA256** key derived via domain-separated **PBKDF2-HMAC-SHA256** (`600,000` iterations, salt `TWIGGYMANIFEST1\x00 || random_16B_salt`) + **HKDF-SHA256** (`info="twiggy-backup-manifest-hmac-v1"`), never reusing AES-256-GCM archive keys or nonces.
  - Enforced four-gate off-site verification across `upload_and_verify_backup`, `download_and_verify_backup`, and `prune_offsite_backups` (`file://`, `s3://`, `gs://`): (1) `TWIGGYMANIFEST1` HMAC-SHA256 + `BACKUP_KEYRING_JSON` support, (2) archive object filename & byte-size binding, (3) SHA-256 digest match, and (4) full AES-256-GCM archive authentication. Unauthenticated legacy manifests are never accepted as authenticated and never drive destructive pruning; non-404 cloud download failures abort pruning immediately before any deletion executes.
- **Task B — Prometheus `/metrics` Survives Redis Failures Without Redis Writes (`4b4bedf`, `rate_limit.py`, `main.py`)**:
  - Removed `check_redis_write_readiness()` from `GET /metrics` completely so scrapes perform **zero Redis writes**.
  - Updated `collect_redis_telemetry()` to read `INFO memory`, `INFO stats`, and `INFO replication` read-only and combined it with passive write-error tracking from `RateLimiterMetrics` (updated by normal rate-limit checks and `/readyz`). `GET /metrics` now always returns HTTP `200` (when authenticated with `METRICS_BEARER_TOKEN`; `404` when unset in production; `401` on wrong/missing token) during Healthy, Redis OOM, `READONLY` replica, and Redis connection-loss states while accurately exporting `twiggy_redis_up`, `twiggy_redis_readonly`, `twiggy_redis_oom_saturated`, memory metrics, and rate-limiter error/503 counters. `/livez` remains independent of Redis (`200`), and `/readyz` continues performing the live write-readiness probe (`503` on OOM/`READONLY`/outage).
- **Task C — Frontend Cart Optimistic Concurrency & Conflict Recovery (`332978f`, `schemas/cart.py`, `api/cart.py`, BFF cart routes, `catalogActions.ts`, `cartConcurrency.ts`, `CartPanel.tsx`, `GenieWorkspace.tsx`, `cart_concurrency.spec.ts`)**:
  - Propagated authoritative `cart.version` (including `version = 0` for initially empty carts; omitted only when unloaded) as `expected_version` across add, replace, remove item, remove incompatible items, and clear cart mutations.
  - Handled `409 CART_VERSION_CONFLICT` without blind retries: refreshes authoritative cart state from `GET /api/cart`, renders a non-blocking conflict banner (`data-testid="cart-conflict-banner"`) in `CartPanel`, marks prior order previews stale, and reports refresh failures honestly without false success.

### Wave 4A.1 Verification Results
- **Backend `pytest` (PostgreSQL `16.16` + Redis `7` `noeviction`)**: **`349 passed`**, `0 failed`, `0 skipped` (`113.10s`).
- **Playwright Chromium E2E (`run_playwright_e2e.sh`)**: **`4 passed`** (`cart_concurrency.spec.ts` `1/1` + `twiggy_e2e.spec.ts` `2/2` in `4.5s` + `expiry_and_replay.spec.ts` `1/1` in `5.0s`); `eval_users_before=402 == eval_users_after=402`, `e2e_db_remaining=0`.
- **Frontend unit tests, typecheck, build & audit**: **`35/35 passed`**, `tsc --noEmit` (`0` errors), `next build` (`19/19` routes), `npm audit` (**`found 0 vulnerabilities`**).
- **Standalone guardrails, Alembic, Promtool, Compose & Dependencies**: **`15/15` guardrails**, `alembic current` (`0005_wave3_db_constraints_and_indexes (head)`), `alembic check` (`No new upgrade operations detected.`), `promtool check rules infra/monitoring/alerts.yml` (`SUCCESS: 5 rules found`), `docker compose config -q` & `docker-compose.prod.yml config -q` (`PASS`), `bash -n infra/scripts/*.sh` (`PASS`), `pip-audit` runtime deps (`No known vulnerabilities found`), dataset SHA-256 & `eval/` untouched.

---

## 16. Production-Hardening Wave 4A — Targeted Audit Remediation (A-01 through A-12)

Following the independent adversarial audit (`92dbcac`), all verified code and local-config findings (**A-01** through **A-12**) were resolved in four grouped commits (`0316dfd`, `b575787`, `f88ac81`, `d032f47`):

- **A-01 & A-05 — Redis 7 Lua `#!lua` OOM Enforcement & Dedicated `noeviction` Rate-Limit Redis (`rate_limit.py`, `docker-compose.prod.yml`, `docs/OPERATIONS.md`)**:
  - Empirically reproduced Redis `7.4.9` `EVAL_COMPAT_MODE` behavior: bare `_REDIS_SLIDING_WINDOW_LUA` skipped `ZADD` OOM checks once `ZREMRANGEBYSCORE` marked the script dirty (`2,132,808` bytes used > `1,536,000` `maxmemory`), whereas prepending `#!lua` (with neither `allow-oom` nor `no-writes`) enforces `maxmemory` **upfront before `EVALSHA`**, immediately raising `OutOfMemoryError` -> HTTP `503 RATE_LIMITER_UNAVAILABLE`.
  - Switched production Redis to `--maxmemory 256mb --maxmemory-policy noeviction` (`mem_limit: 384m` headroom) so active sliding-window buckets cannot be silently evicted, and enforced `RATE_LIMIT_BACKEND=redis` + `RATE_LIMIT_REDIS_FAILURE_MODE=fail_closed` at production startup.
- **A-02, A-04 & A-08 — Multi-Replica Metrics, `/readyz` Write Probe & Production `/metrics` Gate (`rate_limit.py`, `main.py`, `docker-compose.prod.yml`, `infra/monitoring/alerts.yml`)**:
  - Switched production backend to `--workers 1` (scaled horizontally via container replicas) and updated PromQL alerts to `sum(increase(...[5m]))` / `min(twiggy_redis_up)` / `max(...)` (`promtool check rules` -> `5 rules`).
  - Added `check_redis_write_readiness()` (`SET twiggy:health:probe:<uuid> 1 PX 5000 NX` + `DELETE`) to `/readyz` and `/metrics` so OOM (`reason="oom"`) and `READONLY` replicas (`reason="readonly"`) return `503` while `/livez` stays `200`.
  - Disabled `/metrics` (`404`) in production when `METRICS_BEARER_TOKEN` is unset, and validated strong token entropy when set.
- **A-03, A-07, A-10 & A-12 — Trusted Proxy Isolation, Nginx Security Headers, Secret Redaction & BFF Hardening (`docker-compose.prod.yml`, `main.py`, `nginx.conf`, `logging.py`, `providers/base.py`, BFF cart/logout routes)**:
  - Assigned static internal BFF IP (`172.28.0.20` on `172.28.0.0/24`) with default `TRUSTED_PROXY_IPS=172.28.0.20/32`, rejected empty/wildcard `TRUSTED_PROXY_IPS` and `LLM_PROVIDER=mock` eagerly at production startup, repeated all 4 security `add_header` directives in Nginx `/api/chat/stream` and `/mcp` (`nginx -t` passing), expanded `redact_log_text` + `redact_secrets` for `AQ.` Gemini keys, query params, and API-key headers, forwarded `expected_version` on BFF `DELETE /api/cart*`, and added structured warning logs on BFF logout revocation errors.
- **A-06 & A-09 — Verified Cloud Off-Site Retention Pruning & Strict `restore_drill.sh` Validation (`offsite_backup.py`, `restore_drill.sh`)**:
  - Updated `s3://` and `gs://` retention pruning to verify each candidate's `.manifest.json`, SHA-256 checksum, and full AES-256-GCM tags, sort by verified `uploaded_at` UTC timestamp, preserve `>= 3` genuinely verified backups, and ignore corrupt/unverified objects.
  - Restricted `restore_drill.sh --target-db` to `^twiggy_restore_drill_[a-z0-9_]{1,40}$` and parameterized `psql -v target_db=...`.
- **A-11 — Isolated `twiggy_genie_e2e` Playwright Database & Expiry/Replay Coverage (`run_playwright_e2e.sh`, `twiggy_e2e.spec.ts`, `expiry_and_replay.spec.ts`)**:
  - Dedicated disposable `twiggy_genie_e2e` database migrated/seeded fresh and dropped on `EXIT` (`twiggy_genie_eval` user count unchanged), runtime `localStorage`/`sessionStorage` zero-token assertions, plus real 3-second wall-clock preview TTL expiration and single-use confirmation replay E2E tests in Chromium.

### Wave 4A Verification Results
- **Backend `pytest` (PostgreSQL `16.16` + Redis `7` `noeviction`)**: **`342 passed`**, `0 failed`, `0 skipped` (`106.18s`).
- **Playwright Chromium E2E (`run_playwright_e2e.sh`)**: **`3 passed`** (`twiggy_e2e.spec.ts` `2/2` in `4.3s` + `expiry_and_replay.spec.ts` `1/1` in `5.5s`); `eval_users_before=385 == eval_users_after=385`, `e2e_db_remaining=0`.
- **Frontend tests, typecheck, build & audit**: **`30/30 passed`**, `tsc --noEmit` clean, `next build` (`19/19` routes), **`found 0 vulnerabilities`**.
- **Standalone guardrails, Alembic, Nginx, Promtool & Dependencies**: **`15/15` guardrails**, `alembic check` clean, `nginx -t` OK, `promtool check rules` (`5 rules`), `pip-audit` (`0` runtime vulnerabilities; dev-only `pytest 8.4.2` advisory `PYSEC-2026-1845`), dataset SHA-256 & `eval/` untouched.

---

## 15. Production-Hardening Wave 3C (O-1 through O-8) & Pre-3C Cart Concurrency Tests

Following approval of Wave 3B (`afc4e7e`, `85aec95`), two targeted F-16 cart concurrency regression tests and **Wave 3C final operational hardening (`O-1`–`O-8`)** were implemented (`0371b34`) and verified:

- **Targeted Pre-3C Cart Concurrency Regression Tests (`backend/tests/integration/test_wave3b_db_and_mcp.py`)**:
  - `test_f16_concurrent_different_restaurant_inserts_into_initially_empty_cart`: 6-way concurrent `replace_cart=False` inserts from `R001` & `R085` into an initially empty cart (`3` `200`, `3` `409 DIFFERENT_RESTAURANT_IN_CART`, strictly single-restaurant `cart_items` verified in PostgreSQL).
  - `test_f16_two_browser_clients_stale_expected_version_returns_409_conflict`: two independent authenticated clients observing the same `cart.version` produce `200` + `409 CART_VERSION_CONFLICT` both sequentially and under simultaneous `asyncio.gather` race.
- **O-1 — Full-Stack Playwright Chromium E2E (`frontend/playwright.config.ts`, `frontend/e2e/twiggy_e2e.spec.ts`, `infra/scripts/run_playwright_e2e.sh`, `backend/app/agent/providers/e2e_mock.py`)**:
  - Installed `@playwright/test` + Chromium (`0` npm audit vulnerabilities); `LLM_PROVIDER=mock` is strictly rejected when `ENVIRONMENT=production`.
  - Verified all 15 end-to-end flows in real Chromium against live Next.js + FastAPI + PostgreSQL `16.16` + Redis `7`: registration, `HttpOnly` cookie isolation, login, streaming chat, structured catalog actions, cart/profile drift & incompatible-item removal, order preview, reload hydration (valid & invalidated confirmations, zero `cart_snapshot_hash` leak), explicit confirmation, receipt restoration, order tracking & cancellation, allergy decline + cross-conversation isolation, explicit permanent allergy consent, and logout + server-side REST/MCP JWT revocation (`401`).
- **O-2 — Redis Availability, `volatile-ttl`, TLS/Sentinel & Prometheus Metrics (`docker-compose.prod.yml`, `config.py`, `rate_limit.py`, `main.py`, `infra/monitoring/alerts.yml`)**:
  - Updated production Redis to `--maxmemory-policy volatile-ttl` while retaining `RATE_LIMIT_REDIS_FAILURE_MODE=fail_closed`.
  - Added `rediss://` TLS and Redis Sentinel support (`REDIS_SENTINEL_NODES`), enriched `/readyz` with Redis memory/eviction telemetry, added Prometheus `/metrics` (optionally gated by `METRICS_BEARER_TOKEN`), and authored [alerts.yml](file:///Users/sahilnayak/Desktop/India%20AI%20Open/infra/monitoring/alerts.yml) + managed Redis HA guidance in [OPERATIONS.md](file:///Users/sahilnayak/Desktop/India%20AI%20Open/docs/OPERATIONS.md).
- **O-3, O-4, O-5 & O-7 — `TWIGGYGCM2`, Scheduled Backups, Off-Site Upload & Automated Restore Drill (`backup_crypto.py`, `offsite_backup.py`, `infra/scripts/{backup_postgres,scheduled_backup,restore_postgres,restore_drill}.sh`, `infra/systemd/`, `infra/cron/`)**:
  - Implemented `TWIGGYGCM2` with authenticated `key_id` bound into every chunk's GCM AAD, preserved `TWIGGYGCM1` read/verify/decrypt compatibility, and added `inspect`, `BACKUP_KEYRING_JSON` lookup, and zero-plaintext streaming `rekey`.
  - Added overlap-locked `scheduled_backup.sh` (`flock`, exit `4` on overlap, JSON telemetry), opt-in `s3://`/`gs://`/`file://` off-site upload with post-upload SHA-256 + GCM verification, hard floor retaining `>= 3` verified backups, upload-failure local-prune protection, and repeatable `restore_drill.sh` with `trap EXIT` temporary-DB cleanup and protected-DB guardrails.
- **O-6 — TLS Reverse Proxy Reference Configs (`infra/proxy/nginx.conf`, `infra/proxy/Caddyfile`)**:
  - Provided TLS 1.2/1.3 configs with HSTS, unbuffered SSE (`/api/chat/stream`) and MCP (`/mcp`), `128k`/`128KB` MCP body limits, proxy header sanitization, private-CIDR-only `/metrics`, and ACME renewal procedures.
- **O-8 — Overlap-Protected Scheduled Maintenance (`maintenance_service.py`, `infra/scripts/scheduled_maintenance.sh`, `infra/systemd/twiggy-maintenance.*`, `infra/cron/twiggy-ops.cron`)**:
  - Added non-blocking `fcntl.flock` overlap protection (`exit 4`) and structured secret-free JSON telemetry (`duration_seconds`, `status`, row counts).

### Wave 3C Verification Results
- **Backend pytest suite (PostgreSQL `16.16` & Redis `7`)**: **`324 passed`** (`0 failed`, `0 skipped`, `113.93s`), including 2 new F-16 concurrency tests and 6 Wave 3C operational tests (`TWIGGYGCM1/2` compat/tamper/rekey, live Redis 2 MiB `volatile-ttl` saturation/eviction/recovery + `/metrics`, overlap-locked backup + off-site upload/retention/failure-guard + disposable restore drill, overlap-locked maintenance).
- **Playwright Chromium E2E (`run_playwright_e2e.sh`)**: **`2 passed`** (`6.4s`, covering all 15 required browser flows against live Next.js + FastAPI + PG `16.16` + Redis `7`).
- **Frontend tests, typecheck, build & audit**: **`30/30 passed`**, `tsc --noEmit` clean, `next build` (`19/19` routes), `npm audit` (**`found 0 vulnerabilities`**).
- **Standalone guardrail suite (`eval.guardrail_suite`)**: **`15/15 passed`** (`0 failed`).
- **Reverse-proxy syntax validation**: `nginx:1.27-alpine nginx -t` (**`exit 0`**) and `caddy:2-alpine caddy validate` (**`exit 0`, `Valid configuration`**).
- **Live off-site backup & restore drill**: `TWIGGYGCM2` (`key_id=prod-2026-q4`, `482,264` bytes) uploaded to off-site target, downloaded & verified (`alembic_rev=0005_wave3_db_constraints_and_indexes`, `pg_trgm=true`, `table_count=15`, `restaurants=120`, `dishes=3000`, `wave3b_constraints_triggers_indexes=true`, `disposable_db_cleaned=true`, `errors=[]`).
- **Alembic, Compose & Immutability**: `0005_wave3_db_constraints_and_indexes (head)`, `alembic check` (`No new upgrade operations detected.`), both Compose configs valid, dataset SHA-256 & `eval/` untouched.

---

## 14. Production-Hardening F-11 Follow-Up & Wave 3B (F-03, F-16, F-17 & F-20)

Following approval of Wave 3A (`65f74b9`, `d7a699d`), the targeted **F-11 explicit conversation-scoping follow-up** and **Wave 3B database/MCP hardening** were implemented (`afc4e7e`) with additive migration `0005_wave3_db_constraints_and_indexes` (parent `0004_add_revoked_tokens`) and verified against PostgreSQL `16.16` and Redis `7`:

- **F-11 Follow-Up — Strict Explicit Conversation Scoping (`conversation_context.py`, `catalog_service.py`, `cart_service.py`, `order_service.py`)**:
  - Removed latest-conversation inference completely from `resolve_conversation_constraints()` and all catalog/cart/order callers.
  - Requests carrying an explicit `conversation_id` (Genie, MCP via `X-Twiggy-Conversation-Id`, or REST) validate ownership (`404` on cross-user/unknown IDs) and enforce that conversation's temporary unsupported allergens and request cap.
  - Requests without `conversation_id` enforce **permanent profile restrictions (`users.unsupported_allergens`) only** — honoring a user's `"Keep for this chat only"` decline without leaking temporary restrictions into unrelated REST/MCP calls or new conversations.
- **F-03 — Unique Order Lifecycle Event Constraint (`models/order.py`, `0005_wave3_db_constraints_and_indexes.py`)**:
  - Enforced `UNIQUE(order_id, status)` (`uq_order_status_events_order_id_status`) at PostgreSQL level, directly rejecting duplicate lifecycle inserts.
- **F-16 — Financial Arithmetic Checks, Single-Restaurant Cart Triggers & Optional `Cart.version` Concurrency (`models/{order,cart}.py`, `schemas/cart.py`, `services/cart_service.py`, `api/cart.py`, `0005_wave3_db_constraints_and_indexes.py`)**:
  - Added PostgreSQL `CHECK` constraints `ck_order_confirmations_grand_total_arithmetic`, `ck_orders_grand_total_arithmetic`, `ck_orders_cancelled_at_consistency` (`(status = 'CANCELLED') = (cancelled_at IS NOT NULL)`), `ck_order_items_line_total_arithmetic`, and `ck_carts_version_positive` (`version >= 1`).
  - Added concurrency-safe PostgreSQL triggers `trg_cart_items_restaurant_consistency` (acquiring `FOR SHARE` on the parent `carts` row) and `trg_carts_restaurant_change_consistency`, with explicit SQLAlchemy flush ordering in `cart_service.py`.
  - Added optional `expected_version` optimistic concurrency across all cart mutations (`POST /api/cart/items`, `PATCH/DELETE /api/cart/items/{dish_id}`, `DELETE /api/cart`, `POST /api/cart/remove-incompatible`), returning `409 CART_VERSION_CONFLICT` on stale versions.
  - Migration `0005` widens `alembic_version.version_num` to `VARCHAR(64)` and runs a strict read-only 7-check data-integrity preflight before applying constraints (raising `RuntimeError` rather than silently altering inconsistent records).
- **F-17 — Conversation `updated_at` Advancement & Value-Level Telemetry Sanitisation (`orchestrator.py`, `api/conversations.py`, `mcp_server/audit.py`)**:
  - Updated `conversations.updated_at` on every persisted `user`, `tool`, and `assistant` turn (including browse-only turns without constraint updates).
  - Applied value-level `redact_log_text` secret scrubbing (`Bearer` JWTs, Gemini/OpenAI/Anthropic keys, connection URIs) and stripped `cart_snapshot_hash`/`snapshot_hash` across `tool_audit_logs`, persisted `role="tool"` messages, and `GET /api/conversations/{id}/messages`.
- **F-20 — Consolidated MCP Auth Query & PostgreSQL Performance Indexes (`mcp_server/{context,middleware,server}.py`, `models/{catalog,conversation,order,user}.py`, `0005_wave3_db_constraints_and_indexes.py`)**:
  - Consolidated MCP live `User` + `RevokedToken` + optional owned `Conversation` lookup into a **single SQL query** per request in `middleware.py`, detaching and forwarding `ctx.user` so `server.py` executes **zero duplicate `SELECT users` queries**.
  - Added 6 targeted PostgreSQL indexes: `ix_restaurants_city_open_lower_cuisine`, `ix_restaurants_description_trgm` (`GIN gin_trgm_ops`), `ix_restaurants_cuisine_trgm` (`GIN gin_trgm_ops`), `ix_conversations_user_updated`, `ix_order_confirmations_status_expires`, and partial `ix_users_eval_created_at` (`WHERE is_eval_user = true`).

### Wave 3B Verification Results (PostgreSQL `16.16` & Redis `7`)
- **Backend pytest suite**: **`316 passed`** (`0 failed`, `0 skipped`, `91.06s`), including all 8 F-11 follow-up scenarios in `test_wave3a_safety_and_ux.py`, 5 new Wave 3B tests in `test_wave3b_db_and_mcp.py`, and full `0005 -> 0004 -> 0003 -> 0002 -> base -> head` migration cycle in `test_migrations.py`.
- **`EXPLAIN (ANALYZE, FORMAT JSON)` (10,000-restaurant catalogue, default `enable_seqscan = on`)**: Confirmed PostgreSQL planner selects `ix_restaurants_city_open_lower_cuisine`, `ix_restaurants_description_trgm`, and `ix_restaurants_cuisine_trgm`.
- **MCP query count**: Verified strictly `1` consolidated `SELECT users ... LEFT OUTER JOIN revoked_tokens ... LEFT OUTER JOIN conversations` per stateless `POST /mcp` `tools/call` and zero duplicate `SELECT users` queries inside `server.py`.
- **Standalone guardrail suite (`eval.guardrail_suite`)**: **`15/15 passed`** (`0 failed`).
- **Frontend tests, typecheck, build & audit**: **`30/30 passed`**, `tsc --noEmit` (`0` errors), `next build` (`PASS`, `19/19` routes), `npm audit` (`found 0 vulnerabilities`).
- **Alembic & Compose**: `0005_wave3_db_constraints_and_indexes (head)`, `alembic check` (`No new upgrade operations detected.`), `docker compose config -q` & `docker-compose.prod.yml config -q` (`PASS`).
- **Unchanged artifacts**: Original dataset (`data/twiggy_genie_v1/*`, SHA-256 verified), original M6 graders (`eval/graders.py`), and historical `eval/results/*` untouched.
