# Twiggy Genie — India AI Open Hackathon

> **Cumulative Project Record**: This README records only verified facts, executed commands, and actual test results. Updated after every milestone.

---

## 1. Project Overview & Problem Statement

**Twiggy Genie** is an AI-powered conversational food ordering platform built for the **India AI Open Hackathon (Round 2 — AI Engineer Build Track)**.

Users interact with **Genie**—a multi-turn conversational web agent—or connect any external **Model Context Protocol (MCP)** client to search restaurants, browse menus, manage carts, preview orders, place confirmed orders, and track/cancel deliveries. Every critical safety constraint—supported allergens (`7` canonical tags), fail-closed unverifiable allergens, dietary restrictions (`veg`, `jain`, `eggetarian`, `nonveg` — distinct from `dish.veg_type="egg"`), closed restaurants, item availability, 5-minute single-use order confirmations, cart-mutation protection, request-specific spending limits (`max_total_inr`), persistent profile budgets (`budget_inr`), high-value (`>₹2,000`) secondary confirmations, and prompt-injection resilience—is enforced **deterministically in backend code**, never solely via LLM prompts.

---

## 2. Technology Choices & Project Structure

| Layer | Stack (Phase 3A Status) |
|---|---|
| **Frontend** | Next.js 15 (App Router), React 19, TypeScript, Tailwind CSS *(M1 `/register`, `/login`, `/profile` + `HttpOnly` cookie BFF verified; `0` npm vulnerabilities; no commerce/Genie UI built yet)* |
| **Backend** | Python 3.11+, FastAPI, Pydantic v2, SQLAlchemy 2.0 (async + `asyncpg`), Alembic, `argon2-cffi`, `PyJWT`, `uv` *(Phase 1 + M1 auth/profiles/eval-token + Phase 3A catalog search, menus, `SafetyGuardrailService` & `ETAService` verified)* |
| **Database** | PostgreSQL 16 (`postgres:16-alpine`, verified `16.16` with `pg_trgm 1.6`) *(Phase 1 + M1 + Phase 3A verified in Docker PG `16.16`; no new migrations needed since `0002_fix_order_cascade_fks`)* |
| **MCP Server** | Official MCP Python SDK, Streamable HTTP transport at `/mcp`, per-user JWT Bearer auth *(Not Implemented — Phase 4 / M3; JWT verifier reused from M1)* |
| **AI Agent** | Configurable `LLMProvider` (Gemini / OpenAI / Anthropic / Mock), native tool calling via `/mcp` *(Not Implemented — Phase 5 / M4)* |
| **Infrastructure** | Docker (`29.7.2`), Docker Compose (`v5.3.1`), Server-Sent Events (SSE) *(All 3 containers built, started, and verified healthy for M1)* |

### Repository Layout (Phase 3A)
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
│   │       └── 0002_fix_order_cascade_fks.py
│   ├── app/
│   │   ├── main.py               # create_app() factory, lifespan, /health, M1 & Phase 3A routers
│   │   ├── core/                 # config.py, constants.py, db.py, errors.py, logging.py, rate_limit.py, security.py
│   │   ├── models/               # 13 SQLAlchemy 2.0 async ORM models
│   │   ├── schemas/              # auth.py, eval_auth.py, profile.py, catalog.py
│   │   ├── services/             # auth_service.py, eval_auth_service.py, profile_service.py,
│   │   │                         # safety_service.py, eta_service.py, catalog_service.py
│   │   ├── api/                  # deps.py, auth.py, eval_auth.py, profile.py, restaurants.py
│   │   └── seed/load_dataset.py  # Idempotent JSON dataset seeder
│   └── tests/
│       ├── conftest.py
│       ├── unit/                 # test_security.py, test_safety_service.py, test_eta_service.py
│       └── integration/          # test_migrations.py, test_schema.py, test_seed.py, test_health.py,
│                                 # test_auth.py, test_eval_token.py, test_profile_addresses.py,
│                                 # test_catalog_api.py
└── frontend/
    ├── .dockerignore
    ├── Dockerfile
    ├── package.json / package-lock.json
    ├── next.config.ts / tsconfig.json / tailwind.config.ts / postcss.config.mjs
    └── src/
        ├── lib/                  # bff.ts (HttpOnly cookie session proxy), types.ts
        └── app/
            ├── layout.tsx / globals.css / page.tsx
            ├── login/page.tsx
            ├── register/page.tsx
            ├── profile/page.tsx
            └── api/              # Same-origin BFF routes: auth/{register,login,logout,me}, profile/addresses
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
| **M2 + Core M5 (Phase 3): Commerce API, Unified ETA, Safety Guardrails & Lifecycle** | **In Progress (Phase 3A Completed & Verified; 3B/3C Not Implemented)** | **Phase 3A Complete**: `SafetyGuardrailService`, `ETAService`, `GET /api/restaurants` (all 8 filters + `query` + `delivery_address_id`), `GET /api/restaurants/{restaurant_id}/menu` with per-dish safety & ETA annotations, zero-N+1 queries, and `153/153` pytest tests passing against PostgreSQL `16.16`. **Not Implemented**: Phase 3B (cart APIs/mutations) and Phase 3C (order preview, confirmations, placement, lifecycle, cancellation). |
| **M3: MCP Server (`/mcp`, 8 Typed Tools)** | **Not Implemented** | Scheduled for Phase 4. |
| **M4: Genie AI Agent & Next.js Web UI** | **Not Implemented** | M1 auth/profile pages only; Genie agent & commerce UI scheduled for Phase 5. |
| **M5: Backend-Enforced Safety Guardrails** | **In Progress (Core Dish Safety Complete in 3A; Cart/Order/Agent Gates Not Implemented)** | `SafetyGuardrailService` verified across full diet/allergen/fail-closed matrix in Phase 3A; cart/preview/placement enforcement, snapshot hashing, budget gates, and Confirmation Gate scheduled for Phase 3B/3C and Phase 5. |
| **M6: Automated Evaluation Framework (9 Mandatory Metrics)** | **Not Implemented** | Scheduled for Phase 6. |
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

---

## 7. Tests Actually Executed & Results

### Phase 0 Dataset Integrity Checks
- JSON vs. CSV parity across 120 restaurants and 3,000 dishes: **PASS (0 diffs)**
- Referential integrity (`dishes.restaurant_id -> restaurants.id`): **PASS (0 orphans, exact 25 dishes/restaurant)**
- Primary key uniqueness (`R001`–`R120`, `D0001`–`D3000`, intent IDs `1`–`40`): **PASS**
- Null/empty-string check across all required dataset columns: **PASS (0 nulls)**

### Phase 1 + Phase 2 (M1) + Phase 3A Automated Tests (`cd backend && uv run pytest -v` against Docker PostgreSQL `16.16`)
- **Total**: **153 passed, 0 failed, 0 skipped, 0 warnings (`10.39s`)**
  - **Phase 3A Safety Unit Tests (`tests/unit/test_safety_service.py`, 64/64 PASS)**: Full `4×3` user-diet (`veg`, `jain`, `eggetarian`, `nonveg`) × dish-classification (`veg`, `egg`, `nonveg`) × Jain (`True`/`False`/`None`) matrix (`30` cases), all 7 canonical allergens, implicit `egg` from `veg_type="egg"` (even on `allergens=[]` or `NULL`), sorted multi-allergen matches, fail-closed unsupported user allergens (`fish` on `allergens=[]`), `allergens=[]` vs `allergens=NULL` distinction, canonical + unsupported together, `20` `resolve_effective_diet` non-loosening cases, non-mutation assertion, and `assert_dish_safe_for_user` `422 AppError` contract checks.
  - **Phase 3A ETA Unit Tests (`tests/unit/test_eta_service.py`, 25/25 PASS)**: Haversine known-coordinate & antipodal-clamp checks, 5-minute travel floor & rounding boundaries (`11` cases), all 7 dataset prep times, multi-item cart `max(prep_minutes)` helper, authoritative `CITY_CENTROIDS` fallback, invalid input rejection, and exact Bengaluru Intent `#1` reference benchmarks (`D2114` -> `20m`, `D2421` -> `24m`, `D2707` -> `25m`).
  - **Phase 3A Catalog Integration Tests (`tests/integration/test_catalog_api.py`, 25/25 PASS)**: Auth guard (`401`), all 8 search filters + free-text `query` + SQLi safety + default profile city + Bengaluru Intent `#1` combined benchmark (`R085`=20m, `R097`=24m, `R109`=25m) + `spice_level=0`, non-loosening `diet` filter + `eggetarian` vs `veg` `Chocolate Brownie` + Chinese 100% `soy` exclusion + `fish` unsupported fail-closed on `Fish Fry`, valid `R001` menu (`D0001`–`D0025` with duplicate `Rava Upma`), closed `R013` menu (`is_orderable=false`), unavailable dish & all-unavailable restaurant filtering, PostgreSQL `NULL` allergens & `NULL` `jain_friendly` fail-closed handling, prompt-injected `R007` passive data check, unknown restaurant `404`, selected owned address ETA vs cross-user `delivery_address_id` `404` + all-addresses-deleted `city_centroid` fallback + zero cross-user leakage, `19` invalid-filter `422` cases (including forbidden `user_id`/`lat`/`lng`), and SQL query-count assertion (`<= 4` statements, zero N+1).
  - **M1 Regression Tests (26/26 PASS)**: `test_security.py` (`17/17`), `test_auth.py` (`3/3`), `test_eval_token.py` (`3/3`), `test_profile_addresses.py` (`3/3`).
  - **Phase 1 Regression Tests (13/13 PASS)**: `test_health.py` (`3/3`), `test_migrations.py` (`1/1`), `test_schema.py` (`8/8`), `test_seed.py` (`1/1`).

### Docker, Security, Build & Runtime Verifications
- `docker info`: **PASS** (`ServerVersion=29.7.2`, `linux/aarch64`)
- `docker compose config --quiet`: **PASS**
- Isolated Docker Compose stack (`-p twiggy-p1-verify`, ports `55432`/`18000`/`13000`, fresh volume `twiggy-p1-verify_postgres_data`): **PASS** (`postgres:16-alpine`, `backend`, `frontend` all built and reached `healthy`)
- Docker PostgreSQL server & extension: **PASS** (`PostgreSQL 16.16 on aarch64-unknown-linux-musl`, `pg_trgm 1.6`, `120` restaurants / `3,000` dishes preserved)
- Docker `alembic upgrade head` & `alembic check`: **PASS** (`0002_fix_order_cascade_fks (head)`, `No new upgrade operations detected.` — zero new migrations needed for M1 or Phase 3A)
- Docker Backend HTTP smoke tests (`:18000`): **PASS** (`/health` `200`, `/api/eval/token` -> `/api/restaurants` Bengaluru benchmark `R085`=20m/`R097`=24m/`R109`=25m, `/api/restaurants/R085/menu` `D2114`=20m, `/api/restaurants/R013/menu` `is_open=false` & `0/25` orderable, `fish` fail-closed `total=0`, `R999` `404`, invalid filter `422`, plus M1 auth/profile/address CRUD)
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
6. **Phase 3B/3C and M3–M6 unimplemented**: Cart APIs, order preview/placement, confirmations, order lifecycle, MCP server/tools, Genie agent, and M6 evaluation framework are intentionally deferred to subsequent milestones; dataset dishes have no `description` or `ingredients` column and none are fabricated.

---

## 9. Next Milestone

**Phase 3B (M2 + M5): Persistent Cart Management & Cart-Boundary Safety Guardrails**  
*(Phase 3A — Catalog Search, `SafetyGuardrailService` & `ETAService` — is completed and verified against PostgreSQL `16.16` with `153/153` tests passing and `0` npm vulnerabilities. Phase 3 overall remains in progress; stopping here and awaiting review before beginning Phase 3B.)*
