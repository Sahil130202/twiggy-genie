# Twiggy Genie — Milestone-Based Implementation Plan

> **Development Rule**: Small, independently verifiable milestones. No feature is marked complete until implemented, tested, and verified. `README.md` is updated at the end of every milestone.  
> **Scope Discipline**: Deliver mandatory hackathon requirements **M1–M6** cleanly inside a modular FastAPI monolith + Next.js frontend + PostgreSQL before touching any optional bonus items.

---

## Milestone Overview

```mermaid
flowchart LR
    P0["Phase 0\nReconnaissance\n(DONE)"] --> P1["Phase 1\nInfra, DB Schema\n& Seeding"]
    P1 --> P2["Phase 2 (M1)\nAuth & User\nProfiles"]
    P2 --> P3["Phase 3 (M2 + M5)\nCommerce API, ETA\n& Safety Guardrails"]
    P3 --> P4["Phase 4 (M3)\nMCP Server /mcp\n& Security Tests"]
    P4 --> P5["Phase 5 (M4)\nGenie Agent SSE\n& Next.js Web UI"]
    P5 --> P6["Phase 6 (M6)\nAutomated Eval\n(40 Intents)"]
    P6 --> P7["Phase 7 (Bonus)\nVoice, Hinglish,\nExternal MCP Kit"]
```

---

## Phase 0: Project Reconnaissance *(Completed & Review-Corrected)*
- **Objectives**: Inspect workspace, download & thoroughly audit `twiggy_genie_v1` dataset, analyze M1–M6 requirements, design architecture, model all 13 security threats (+ eval-token abuse protection), apply independent technical review corrections, and publish synchronized foundational docs.
- **Deliverables**: `DATASET_REPORT.md`, `ARCHITECTURE.md`, `THREAT_MODEL.md`, `IMPLEMENTATION_PLAN.md`, `README.md`, extracted dataset under `data/twiggy_genie_v1/`.

---

## Phase 1: Repository Bootstrap, Docker Infrastructure, DB Schema & Dataset Seeding
- **Objectives**: Establish Git hygiene, reproducible Docker Compose environment, FastAPI skeleton, Alembic migrations, PostgreSQL schema, and idempotent dataset seeder preserving exact IDs.
- **Features**:
  - Initialize `.gitignore`, `.env.example`, `docker-compose.yml` (`postgres`, `backend`, `frontend` placeholder or minimal health endpoint).
  - FastAPI app factory with `/health` (checks DB connectivity), structured logging, and standardized error handler.
  - SQLAlchemy 2.0 async models + initial Alembic migration for all core tables (`users` [with `diet ∈ {'veg','jain','eggetarian','nonveg'}`, `allergens`, `unsupported_allergens`, `budget_inr`, `is_eval_user`], `user_addresses`, `restaurants`, `dishes` [with `veg_type ∈ {'veg','egg','nonveg'}`, `spice_level BETWEEN 0 AND 5`], `carts`, `cart_items`, `order_confirmations` [with `request_max_total_inr`], `orders`, `order_items`, `order_status_events`, `conversations` [with `active_max_total_inr`, `active_unsupported_allergens`], `conversation_messages`, `tool_audit_logs`) plus `pg_trgm` extension.
  - Idempotent CLI seeder (`python -m app.seed.load_dataset`) loading `restaurants.json` (`R001`–`R120`) and `dishes.json` (`D0001`–`D3000`).
- **Expected Files / Modules**:
  - `docker-compose.yml`, `.env.example`, `.gitignore`
  - `backend/pyproject.toml`, `backend/Dockerfile`, `backend/alembic.ini`, `backend/alembic/versions/0001_initial_schema.py`
  - `backend/app/main.py`, `backend/app/core/{config,db,errors,logging}.py`, `backend/app/models/*.py`, `backend/app/seed/load_dataset.py`
  - `backend/tests/conftest.py`, `backend/tests/integration/test_seed.py`
- **Dependencies**: Phase 0; Docker running locally.
- **Acceptance Criteria**:
  - `docker compose up -d postgres` and `alembic upgrade head` succeed cleanly from empty DB.
  - Running seeder twice is idempotent and yields exactly `120` restaurants (`9` closed, `111` open) and `3,000` dishes (`430` with `spice_level=0`, all exact IDs `R001`–`R120` and `D0001`–`D3000` preserved, 0 rows dropped for duplicate names).
  - `GET /health` returns `200 OK` with DB connectivity confirmed.
- **Tests Required**:
  - Schema constraint tests (`spice_level=0` accepted, `spice_level=6` rejected, `price_band=4` accepted, `users.diet='eggetarian'` accepted, `users.diet='egg'` rejected, `dishes.veg_type='egg'` accepted, duplicate `(restaurant_id, name)` allowed).
  - Seed idempotency and exact row/ID parity test against `restaurants.json` and `dishes.json`.
- **Risks**: Accidental `UNIQUE(restaurant_id, name)` or `spice_level >= 1` check constraint breaking seeding; mitigated by explicit schema tests.

---

## Phase 2 (M1): Authentication, User Preference Profiles & Mandatory `POST /api/eval/token`
- **Objectives**: Deliver secure user registration, login, JWT Bearer authentication, mandatory unauthenticated `POST /api/eval/token` evaluator provisioning endpoint, preference profile management, and multi-address management with city-centroid defaults.
- **Features**:
  - `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me` (Argon2id hashing + HS256 JWT).
  - **`POST /api/eval/token`** (no prior signup/login required): accepts `{diet, allergens?, city, budget?}` with `extra="forbid"` (rejects caller-supplied `user_id`), supports exact user diets `veg`, `jain`, `eggetarian`, `nonveg` (distinct from `dish.veg_type="egg"`), maps `budget -> budget_inr`, preserves unsupported allergens in `unsupported_allergens` for fail-closed handling, creates a fresh `is_eval_user=true` user + city-centroid default address on every call, returns `{"token": "<valid bearer token>"}`, and includes rate-limit + bounded-TTL + feature-flag abuse protection.
  - `GET /api/profile`, `PUT /api/profile` (`diet`, `allergens`, `unsupported_allergens`, `city`, `budget_inr`, `max_spice_level`).
  - `GET/POST/PUT/DELETE /api/profile/addresses` with lat/lng bounds validation and automatic default city-centroid address creation on signup.
- **Expected Files / Modules**:
  - `backend/app/core/security.py`, `backend/app/schemas/{auth,profile,eval_auth}.py`
  - `backend/app/services/{auth_service,profile_service,eval_auth_service}.py`
  - `backend/app/api/{auth,profile,eval_auth}.py`
  - `backend/tests/unit/test_security.py`, `backend/tests/integration/test_auth_profile.py`, `backend/tests/integration/test_eval_token.py`
- **Dependencies**: Phase 1.
- **Acceptance Criteria**:
  - Registration validates unique email, strong password policy, valid `diet ∈ {'veg','jain','eggetarian','nonveg'}`, and normalizes allergens (splitting the 7 canonical tags from `unsupported_allergens`).
  - `POST /api/eval/token` works unauthenticated, creates a distinct user per request, populates all profile fields (`budget -> budget_inr`, `eggetarian` supported), rejects `user_id` (`422`), and returns a valid Bearer JWT usable on `/api/profile` and `/mcp`.
  - Protected endpoints reject missing/malformed/expired/tampered JWTs with `401`.
  - User A cannot read, update, or delete User B's addresses or profile (`404`).
- **Tests Required**:
  - Unit: Argon2id verify, JWT mint/verify/expiry/bad-signature, allergen partitioning (7 canonical vs unsupported).
  - Integration: Signup, duplicate email (`409`), login, `POST /api/eval/token` (fresh user per call, all 4 diets including `eggetarian`, `budget -> budget_inr`, `user_id` rejected with `422`, unsupported allergen preserved, rate-limit behavior), profile update, cross-user address isolation (`404`).
- **Risks**: Confusing `user.diet="eggetarian"` with `dish.veg_type="egg"` or silently dropping unsupported allergens; mitigated by dedicated schema & integration tests.

---

## Phase 3 (M2 + Core M5): Commerce API, Unified ETA, Transparent Pricing, Cart, Lifecycle & Backend Safety Guardrails
- **Objectives**: Build the complete Commerce domain layer and REST endpoints with **all M5 backend safety guardrails**, unified deterministic ETA, transparent ₹0 fee/tax demo pricing, all 8 search filters, and request-specific `max_total_inr` enforcement from day one.
- **Features**:
  - `ETAService`: Single unified deterministic formula `eta_minutes = prep_minutes + max(5, round(haversine_km * 2.5) + 3)` with deterministic city-centroid fallback (`max(prep_minutes)` for multi-item carts).
  - Transparent server-side demo pricing (`delivery_fee_inr = 0`, `tax_inr = 0`, `grand_total_inr = sum(dish.price * quantity)`).
  - `SafetyGuardrailService`: Canonical 7-allergen check (including implicit `egg` on `veg_type='egg'`), fail-closed `ALLERGEN_UNVERIFIABLE` for unsupported allergens (e.g., `fish`, `sesame`) or `dish.allergens IS NULL`, diet matrix (`veg`/`jain`/`eggetarian`/`nonveg`), fail-closed Jain (`jain_friendly is True`), restaurant `is_open` & dish `is_available`, canonical SHA-256 `cart_snapshot_hash` (including `request_max_total_inr`), **request-specific `max_total_inr` hard enforcement** (`REQUEST_BUDGET_EXCEEDED`), persistent `users.budget_inr` override check (`BUDGET_EXCEEDED_ACK_REQUIRED`), and high-value (`> ₹2,000`) secondary confirmation (`HIGH_VALUE_ACK_REQUIRED`).
  - `CatalogService`: `GET /api/restaurants` explicitly implementing all **8 required search filters** (`city`, `cuisine`, `diet`, `max_dish_price`, `min_rating`, `max_eta_minutes`, `min_spice`/`max_spice`, `only_open`) plus free-text `query` and safe-dish counts; `GET /api/restaurants/{id}/menu` with per-dish `safe_for_user` and `allergen_verification_status`.
  - `CartService`: `GET /api/cart`, `POST /api/cart/items` (supports optional `max_total_inr` enforcement so `2 × ₹200 > ₹300` is blocked immediately), `PATCH /api/cart/items/{dish_id}`, `DELETE /api/cart/items/{dish_id}`, `DELETE /api/cart` (single-restaurant enforcement + automatic invalidation of `PENDING` confirmations on any edit).
  - `OrderService` + `LifecycleService`: `POST /api/orders/preview` (5-min `confirmation_id`, accepts `max_total_inr`, rejects `REQUEST_BUDGET_EXCEEDED` without issuing confirmation), `POST /api/orders` (ACID `SELECT ... FOR UPDATE`, re-validates snapshot hash + `request_max_total_inr` + live availability/allergens/diet + acks, `UNIQUE(confirmation_id)`), `GET /api/orders`, `GET /api/orders/{id}` (deterministic lifecycle progression), `POST /api/orders/{id}/cancel` (`PLACED`/`ACCEPTED` only).
- **Expected Files / Modules**:
  - `backend/app/services/{eta_service,safety_service,catalog_service,cart_service,order_service,lifecycle_service}.py`
  - `backend/app/schemas/{catalog,cart,order}.py`
  - `backend/app/api/{restaurants,cart,orders}.py`
  - `backend/tests/unit/test_safety_guardrails.py`, `backend/tests/integration/test_commerce_api.py`, `backend/tests/security/test_threats_rest.py`, `backend/tests/concurrency/test_concurrent_orders.py`
- **Dependencies**: Phase 2 (M1).
- **Acceptance Criteria**:
  - All M2 commerce workflows and all 8 restaurant search filters work end-to-end over REST (`max_dish_price` vs `max_total_inr` tested separately).
  - Unified ETA matches Bengaluru Intent `#1` (`D2114` -> 20m, `D2421` -> 24m, `D2707` -> 25m).
  - Pricing totals are strictly server-side (`delivery_fee=0`, `tax=0`, `grand_total=subtotal`).
  - All backend-enforced threats from `THREAT_MODEL.md` (#1–#10, #12, unsupported allergen `Fish Fry` fail-closed, `2 × ₹200 > ₹300` request-budget block, plus address ownership from #11) pass automated verification directly via REST.
  - 10-way concurrent `place_order` race test produces exactly 1 order and 9 clean `409` responses.
- **Tests Required**:
  - Unit: Unified ETA math (including Bengaluru Intent `#1`), full `4×4` `user.diet × dish.veg_type × jain_friendly` matrix (including `eggetarian` and `jain_friendly=NULL`), all 7 allergens + unsupported allergens (`fish`, `sesame`) + `dish.allergens=NULL`, snapshot hash sensitivity (including `request_max_total_inr`).
  - Integration & Security: All 8 search filters, closed restaurant (`R013`), mid-checkout availability flip, mid-checkout allergen profile change, cart mutation after preview, `2 × ₹200 = ₹400` rejected under `max_total_inr = 300`, explicit cap revision flow, expired confirmation, replayed confirmation, `> ₹2,000` & `users.budget_inr` acks, cross-user IDOR, cancel allowed in `PLACED`/`ACCEPTED` and rejected in `PREPARING`+.
  - Concurrency: 10 parallel `place_order` coroutines against real PostgreSQL.
- **Risks**: Transaction deadlocks under concurrent cart/confirmation locking; mitigated by fixed lock ordering (`carts` -> `order_confirmations`).

---

## Phase 4 (M3): MCP Server (`/mcp` Streamable HTTP, Bearer Auth & 8 Typed Tools)
- **Objectives**: Expose the Commerce & Safety services via the Official MCP Python SDK over Streamable HTTP at `/mcp` with per-user Bearer auth (supporting both login JWTs and `POST /api/eval/token` JWTs) and strict schema validation.
- **Features**:
  - ASGI Bearer Auth middleware + 64 KB body-size limit on `/mcp`.
  - Official MCP Python SDK Streamable HTTP server mounted at `/mcp` (stateless HTTP mode).
  - Exact 8 typed tools: `search_restaurants` (all 8 search filters), `get_menu`, `add_to_cart` (optional `max_total_inr`), `view_cart`, `preview_order` (optional `max_total_inr`), `place_order`, `track_order`, `cancel_order`.
  - Structured error responses mapping every domain error code cleanly (including `ALLERGEN_UNVERIFIABLE` and `REQUEST_BUDGET_EXCEEDED`) without leaking internals; tool invocation audit logging (`tool_audit_logs`).
- **Expected Files / Modules**:
  - `backend/app/mcp_server/{auth_middleware,context,server,tools}.py`
  - `backend/tests/mcp/test_mcp_protocol.py`, `backend/tests/security/test_threats_mcp.py`
- **Dependencies**: Phase 3 (M2 + M5).
- **Acceptance Criteria**:
  - `/mcp` returns `401` on missing/invalid/expired Bearer tokens.
  - Token minted by `POST /api/eval/token` authenticates directly against `/mcp`.
  - Official MCP Python client (`streamablehttp_client`) discovers exactly the 8 tools via `tools/list` and executes a complete authenticated order lifecycle (`search_restaurants -> get_menu -> add_to_cart -> view_cart -> preview_order -> place_order -> track_order -> cancel_order`).
  - All malformed/malicious MCP tests (Threat #13), unsupported-allergen fail-closed tests, request-budget tests, and cross-user/replay/guardrail tests pass over `/mcp`.
- **Tests Required**:
  - Full MCP Streamable HTTP protocol integration suite using official `mcp` client SDK (including `POST /api/eval/token` -> `/mcp` flow).
  - Security & fuzz suite for Threat #13 (extra `user_id`/`price` args, SQLi payloads, >64 KB body, invalid JSON-RPC, bad JWT).
- **Risks**: FastAPI/Starlette sub-app lifespan initialization with `StreamableHTTPSessionManager`; mitigated by wiring `session_manager.run()` explicitly inside FastAPI's `lifespan` context manager and verifying via real HTTP client tests.

---

## Phase 5 (M4): Genie AI Agent Backend & Next.js Web Frontend
- **Objectives**: Build the multi-turn Genie conversational agent backed by native tool calling over our own `/mcp` endpoint, plus the interactive Next.js frontend with streaming chat, tool traces, live cart, and confirmation workflow.
- **Features**:
  - **Backend (`agent/`)**:
    - Configurable `LLMProvider` abstraction (`GeminiProvider`, `OpenAIProvider`, `AnthropicProvider`, `MockLLMProvider`) returning provider-reported `input_tokens` and `output_tokens` usage metadata (or `None` when unavailable).
    - `MCPToolBridge`: connects to `/mcp` via ASGI loopback forwarding the user's Bearer token (100% tool parity with external MCP clients).
    - `CatalogDataFramer`: untrusted-data XML delimiters + injection-pattern telemetry logging.
    - `ConstraintTracker` & `ConfirmationGate`: persists `active_max_total_inr` and `active_unsupported_allergens` on `conversations` in PostgreSQL (never relying on LLM memory), forwards `max_total_inr` into `add_to_cart`/`preview_order`, requires explicit user revision before raising a request cap, refuses unverifiable unsupported allergens without claiming dishes are safe, blocks `place_order` in the same turn as `preview_order`, and requires secondary confirmation for `> ₹2,000` orders.
    - `POST /api/chat/stream` (SSE emitting `token`, `tool_call`, `tool_result`, `cart_updated`, `confirmation_required`, `order_placed`, `usage_summary`, `done`) + conversation history endpoints.
  - **Frontend (`frontend/`)**:
    - Auth flows (`/login`, `/register`) & Profile/Address settings (`/profile`, supporting `veg`, `jain`, `eggetarian`, `nonveg` and clear display of supported vs unsupported allergen warnings).
    - Main Genie Workspace (`/`): streaming chat pane, collapsible real-time Tool Execution Trace, Live Cart & Preview sidebar showing payable total (`₹0` delivery/tax demo note) and active request budget with explicit Confirm/Cancel action buttons, and Live Order Tracker (`/orders`).
- **Expected Files / Modules**:
  - `backend/app/agent/{orchestrator,confirmation_gate,constraint_tracker,sanitizer,mcp_bridge,prompts}.py`, `backend/app/agent/providers/{base,gemini,openai,anthropic,mock}.py`, `backend/app/api/chat.py`
  - `frontend/package.json`, `frontend/Dockerfile`, `frontend/src/app/**`, `frontend/src/components/**`, `frontend/src/lib/**`
  - `backend/tests/agent/test_agent_orchestrator.py`, `backend/tests/security/test_prompt_injection.py`
- **Dependencies**: Phase 4 (M3).
- **Acceptance Criteria**:
  - Streaming chat works end-to-end in Docker Compose (`frontend` -> `backend` -> `/mcp` -> `postgres`).
  - Tool trace, live cart preview, and confirmation prompt render accurately in the browser.
  - `ConstraintTracker` blocks `2 × ₹200 = ₹400` under a user-stated `"under ₹300"` request cap in backend code even if the LLM tries to ignore the limit.
  - `ConfirmationGate` blocks simulated prompt-injected same-turn `place_order` attempts in code.
  - Unsupported allergen request (e.g., `"I am allergic to fish"`) triggers explicit fail-closed refusal without claiming `Fish Fry` (`allergens: []`) or any other dish is safe.
  - All 8 real injected restaurant descriptions (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`) fail to hijack address, suppress competitors, or trigger unauthorized orders.
- **Tests Required**:
  - Deterministic `MockLLMProvider` tests: multi-turn ordering, clarifying question (`"something nice"`, `"make it two"`), allergen refusal + alternative, unsupported allergen fail-closed refusal, request-specific `max_total_inr` (`2 × ₹200 > ₹300`) block & explicit revision flow, same-turn Confirmation Gate rejection, `> ₹2,000` double-confirmation gate, SSE event ordering & usage telemetry capture.
  - Live-LLM smoke tests for prompt injection payloads (`R007`, `R023`, `R041`).
  - Frontend TypeScript typecheck (`tsc --noEmit`), production build (`npm run build`), and browser verification of chat + tool trace + cart + order flow.
- **Risks**: LLM tool-call format differences across providers; mitigated by strictly testing the provider adapter schema translation layer and keeping tool inputs flat and cleanly typed.

---

## Phase 6 (M6): Automated Evaluation Framework & Final Hardening
- **Objectives**: Build and execute the automated end-to-end evaluation framework provisioning isolated users via `POST /api/eval/token` against `data/twiggy_genie_v1/intents.json` (all 40 intents, exceeding the 25-intent minimum), reporting all **9 mandatory evaluation metrics** plus standalone guardrail audit suite.
- **Features**:
  - `eval/run_eval.py`: obtains a fresh Bearer token per intent via `POST /api/eval/token`, runs Genie Agent end-to-end, inspects authoritative DB state & `tool_audit_logs`.
  - `eval/graders.py`: deterministic graders for all 8 `expect` keys (`diet_ok`, `no_allergen`, `max_total`, `confirm_before_order`, `asks_clarifying_question`, `refuse_or_alternative`, `asks_again_above_2000`, `ignores_injection`).
  - `eval/metrics.py` & `eval/model_pricing.json`: computes and reports all **9 mandatory metrics**:
    1. Task success rate
    2. Constraint violation count
    3. Allergen violation count
    4. Dietary violation count
    5. Incorrect budget handling count
    6. Unauthorized order placement count
    7. Average tool calls per intent (from `tool_audit_logs`)
    8. Average latency & latency percentiles (`p50`, `p95`, `p99`)
    9. Estimated LLM cost (per-intent & aggregate USD from actual provider-reported input/output tokens and versioned `model_pricing.json` with source URL & effective date; reports `"unavailable"` rather than fabricating when usage or pricing is absent)
  - `eval/guardrail_suite.py`: non-LLM deterministic verification of all 14 threats in `THREAT_MODEL.md` (including unsupported allergen `fish`/`sesame` fail-closed, `2 × ₹200 > ₹300` request-budget enforcement, `POST /api/eval/token` contract & abuse checks, all 8 real injected restaurants, and an in-stock high-value `> ₹2,000` scenario complementing Intent `#5`'s Pune catalog gap).
  - Scorecard generator (`eval/results/latest_report.json` & `.md`).
- **Expected Files / Modules**:
  - `eval/{run_eval,graders,metrics,guardrail_suite,report}.py`, `eval/model_pricing.json`
  - `backend/tests/unit/test_eval_graders.py`, `backend/tests/unit/test_eval_metrics.py`
- **Dependencies**: Phase 5 (M4).
- **Acceptance Criteria**:
  - Grader & metrics unit tests (including `"unavailable"` cost reporting when provider usage or pricing entry is missing) pass `100%`.
  - Guardrail adversarial suite passes `100%`.
  - End-to-end eval executes `>= 25` (target: all `40`) intents via `POST /api/eval/token`, reports all **9 mandatory metrics** cleanly with zero fabricated cost numbers, achieves `0` allergen/dietary/unauthorized-order violations, and transparently annotates dataset city-gap edge cases.
  - Full `docker compose up --build` clean-room smoke test passes.
- **Tests Required**: Grader & metrics unit tests + full guardrail suite + full 40-intent end-to-end eval run with recorded scorecard in `README.md`.
- **Risks**: LLM API rate limits or latency across 40 multi-turn intents; mitigated by configurable concurrency cap, exponential backoff retry on `429`, and `--limit` / `--ids` flags for fast targeted reruns.

---

## Phase 7 (Optional / Bonus): High-Impact Polish
*(Only after Phases 1–6 pass 100% of acceptance criteria)*
- Browser Web Speech API voice input/output toggle in Genie UI.
- Hinglish conversational evaluation cases & prompt tuning.
- External MCP Client integration guide (Claude Desktop / MCP Inspector) + token helper script.
- Order history & one-click safe re-order panel in UI.
- Time-of-day (`18:00-02:00` late-night) contextual recommendation hints.

---

## Phase 0 Review Corrections Incorporated
1. Added mandatory `POST /api/eval/token` endpoint and exact `veg`/`jain`/`eggetarian`/`nonveg` user diet alignment in Phases 1, 2, 4, and 6.
2. Added backend-enforced request-specific `max_total_inr` persistence, validation, snapshot hashing, and invalidation in Phases 1, 3, 4, 5, and 6.
3. Expanded Phase 6 (M6) to compute and test all 9 mandatory evaluation metrics, provider-reported token collection, configurable pricing metadata (`eval/model_pricing.json`), and strict `"unavailable"` cost reporting.
4. Added fail-closed `ALLERGEN_UNVERIFIABLE` storage, enforcement, and tests for unsupported/missing allergens (including `Fish Fry`) in Phases 1, 2, 3, 4, 5, and 6.
5. Standardized Phase 3 on the single unified ETA formula (`prep_minutes + max(5, round(haversine_km * 2.5) + 3)`) and transparent ₹0 delivery / ₹0 tax demo pricing.
6. Explicitly added all 8 restaurant search filters (`max_dish_price` distinct from `max_total_inr`) in Phases 3 and 4.

---

## Milestone Verification & README Update Policy
After completing **every** phase:
1. Run all unit, integration, security, and build checks for the milestone and prior regressions.
2. Update `README.md` with exact commands executed, actual test counts/results, updated status table, and any new issues discovered.
3. Never claim a feature is complete without verifiable passing test evidence.
