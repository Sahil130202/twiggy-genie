import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import {
  buildUpstreamForwardingHeaders,
  buildValidatedPaginationQuery,
  isValidUuid,
} from "../src/lib/bffSecurity.ts";
import { hydrateTurnsFromMessages } from "../src/lib/conversationHydration.ts";
import type {
  ActiveConfirmationState,
  ConversationMessage,
  OrderRecord,
} from "../src/lib/types.ts";

const CONV_ID = "11111111-1111-4111-8111-111111111111";
const CONF_ID = "22222222-2222-4222-8222-222222222222";
const ORDER_ID = "33333333-3333-4333-8333-333333333333";

function makePreviewToolMessages(): ConversationMessage[] {
  const turnId = "turn-preview-1";
  return [
    {
      id: "msg-u1",
      conversation_id: CONV_ID,
      turn_id: turnId,
      role: "user",
      content: "Preview my order",
      metadata: {},
      created_at: "2026-12-27T10:00:00Z",
    },
    {
      id: "msg-t1",
      conversation_id: CONV_ID,
      turn_id: turnId,
      role: "tool",
      content: JSON.stringify({
        confirmation_id: CONF_ID,
        restaurant_id: "R001",
        restaurant_name: "Chaat Hub 1",
        items: [
          {
            dish_id: "D0001",
            dish_name: "Paneer Tikka",
            quantity: 2,
            unit_price_inr: 1200,
            line_total_inr: 2400,
          },
        ],
        subtotal_inr: 2400,
        delivery_fee_inr: 0,
        tax_inr: 0,
        grand_total_inr: 2400,
        eta_minutes: 25,
        profile_budget_inr: 500,
        request_max_total_inr: null,
        requires_high_value_ack: true,
        requires_budget_override_ack: true,
        expires_at: "2099-01-01T00:05:00Z",
      }),
      metadata: { tool_name: "preview_order", is_error: false },
      created_at: "2026-12-27T10:00:01Z",
    },
    {
      id: "msg-a1",
      conversation_id: CONV_ID,
      turn_id: turnId,
      role: "assistant",
      content: "Here is your order preview.",
      metadata: {},
      created_at: "2026-12-27T10:00:02Z",
    },
  ];
}

function makeActiveConfirmation(
  overrides: Partial<ActiveConfirmationState> = {},
): ActiveConfirmationState {
  return {
    confirmation_id: CONF_ID,
    status: "PENDING",
    is_actionable: true,
    stale_reason: null,
    restaurant_id: "R001",
    restaurant_name: "Chaat Hub 1",
    items: [
      {
        dish_id: "D0001",
        dish_name: "Paneer Tikka",
        quantity: 2,
        unit_price_inr: 1200,
        line_total_inr: 2400,
      },
    ],
    subtotal_inr: 2400,
    delivery_fee_inr: 0,
    tax_inr: 0,
    grand_total_inr: 2400,
    eta_minutes: 25,
    delivery_address: { id: "addr-1", label: "Home", city: "Bengaluru" },
    profile_budget_inr: 500,
    request_max_total_inr: null,
    requires_high_value_ack: true,
    requires_budget_override_ack: true,
    high_value_ack_granted: true,
    budget_override_ack_granted: false,
    secondary_confirmation_required: true,
    missing_acknowledgments: ["budget_override"],
    expires_at: "2099-01-01T00:05:00Z",
    server_now: "2026-12-27T10:01:00Z",
    ...overrides,
  };
}

describe("F-15 backend-authoritative reload hydration", () => {
  it("restores active PENDING ConfirmationCard with partial acknowledgement state", () => {
    const turns = hydrateTurnsFromMessages(makePreviewToolMessages(), {
      activeConfirmation: makeActiveConfirmation(),
    });
    const assistant = turns.find((t) => t.role === "assistant");
    assert.ok(assistant);
    assert.ok(assistant.confirmation);
    assert.equal(assistant.confirmationStale, false);
    assert.equal(assistant.confirmation.confirmation_id, CONF_ID);
    assert.equal(assistant.confirmation.high_value_ack_granted, true);
    assert.equal(assistant.confirmation.budget_override_ack_granted, false);
    assert.equal(assistant.confirmation.secondary_confirmation_required, true);
  });

  it("never restores old tool history as actionable without matching backend PENDING state", () => {
    // Missing backend activeConfirmation -> MUST be stale even with future expires_at in old tool JSON!
    const turnsNoBackend = hydrateTurnsFromMessages(makePreviewToolMessages(), {
      activeConfirmation: null,
    });
    const a1 = turnsNoBackend.find((t) => t.role === "assistant");
    assert.ok(a1?.confirmation);
    assert.equal(a1?.confirmationStale, true);

    // Backend reports EXPIRED -> stale with reason
    const turnsExpired = hydrateTurnsFromMessages(makePreviewToolMessages(), {
      activeConfirmation: makeActiveConfirmation({
        status: "EXPIRED",
        is_actionable: false,
        stale_reason: "This order preview has expired.",
      }),
    });
    const a2 = turnsExpired.find((t) => t.role === "assistant");
    assert.equal(a2?.confirmationStale, true);
    assert.match(a2?.confirmationStaleReason ?? "", /expired/i);

    // Backend reports CONSUMED -> stale
    const turnsConsumed = hydrateTurnsFromMessages(makePreviewToolMessages(), {
      activeConfirmation: makeActiveConfirmation({
        status: "CONSUMED",
        is_actionable: false,
        stale_reason: "This order has already been placed.",
      }),
    });
    const a3 = turnsConsumed.find((t) => t.role === "assistant");
    assert.equal(a3?.confirmationStale, true);
  });

  it("restores placed-order receipt and overlays live order status", () => {
    const turnId = "turn-place-1";
    const messages: ConversationMessage[] = [
      {
        id: "m-u",
        conversation_id: CONV_ID,
        turn_id: turnId,
        role: "user",
        content: "Yes, confirm order",
        metadata: {},
        created_at: "2026-12-27T10:02:00Z",
      },
      {
        id: "m-t",
        conversation_id: CONV_ID,
        turn_id: turnId,
        role: "tool",
        content: JSON.stringify({
          id: ORDER_ID,
          confirmation_id: CONF_ID,
          restaurant_id: "R001",
          restaurant_name: "Chaat Hub 1",
          status: "PLACED",
          delivery_address_snapshot: "Home, Bengaluru",
          subtotal_inr: 2400,
          delivery_fee_inr: 0,
          tax_inr: 0,
          grand_total_inr: 2400,
          eta_minutes: 25,
          placed_at: "2026-12-27T10:02:01Z",
          cancelled_at: null,
          items: [],
          status_events: [],
        }),
        metadata: { tool_name: "place_order", is_error: false },
        created_at: "2026-12-27T10:02:01Z",
      },
      {
        id: "m-a",
        conversation_id: CONV_ID,
        turn_id: turnId,
        role: "assistant",
        content: "Order placed!",
        metadata: {},
        created_at: "2026-12-27T10:02:02Z",
      },
    ];
    const liveOrders: OrderRecord[] = [
      {
        id: ORDER_ID,
        confirmation_id: CONF_ID,
        restaurant_id: "R001",
        restaurant_name: "Chaat Hub 1",
        status: "PREPARING",
        delivery_address_snapshot: "Home, Bengaluru",
        subtotal_inr: 2400,
        delivery_fee_inr: 0,
        tax_inr: 0,
        grand_total_inr: 2400,
        eta_minutes: 25,
        placed_at: "2026-12-27T10:02:01Z",
        cancelled_at: null,
        items: [],
        status_events: [],
      },
    ];

    const turns = hydrateTurnsFromMessages(messages, { orders: liveOrders });
    const assistant = turns.find((t) => t.role === "assistant");
    assert.ok(assistant?.placedOrder);
    assert.equal(assistant.placedOrder.id, ORDER_ID);
    assert.equal(assistant.placedOrder.status, "PREPARING");
  });
});

describe("F-23 BFF UUID validation, pagination, trusted IP forwarding & error boundaries", () => {
  it("validates UUIDs strictly and rejects traversal/malformed strings", () => {
    assert.equal(isValidUuid(CONV_ID), true);
    assert.equal(isValidUuid("not-a-uuid"), false);
    assert.equal(isValidUuid("../health"), false);
    assert.equal(isValidUuid(`${CONV_ID}/extra`), false);
  });

  it("validates bounded pagination query parameters", () => {
    const ok = buildValidatedPaginationQuery(new URLSearchParams("limit=25&offset=50"), {
      maxLimit: 100,
    });
    assert.equal(ok.ok, true);
    if (ok.ok) assert.equal(ok.queryString, "?limit=25&offset=50");

    const empty = buildValidatedPaginationQuery(new URLSearchParams(""), { maxLimit: 100 });
    assert.equal(empty.ok, true);
    if (empty.ok) assert.equal(empty.queryString, "");

    assert.equal(
      buildValidatedPaginationQuery(new URLSearchParams("limit=101"), { maxLimit: 100 }).ok,
      false,
    );
    assert.equal(
      buildValidatedPaginationQuery(new URLSearchParams("limit=0"), { maxLimit: 100 }).ok,
      false,
    );
    assert.equal(
      buildValidatedPaginationQuery(new URLSearchParams("offset=-5"), { maxLimit: 100 }).ok,
      false,
    );
    assert.equal(
      buildValidatedPaginationQuery(new URLSearchParams("limit=abc"), { maxLimit: 100 }).ok,
      false,
    );
  });

  it("forwards X-Forwarded-For ONLY when TRUST_PROXY_HEADERS=true and always sets clean X-Request-Id", () => {
    const incoming = new Headers({
      "x-forwarded-for": "198.51.100.12, bad-token, 10.0.0.2",
      "x-request-id": "req-abc_123",
    });

    const untrusted = buildUpstreamForwardingHeaders(incoming, {
      TRUST_PROXY_HEADERS: "false",
    });
    assert.equal(untrusted.headers["X-Forwarded-For"], undefined);
    assert.equal(untrusted.headers["X-Request-Id"], "req-abc_123");

    const trusted = buildUpstreamForwardingHeaders(incoming, {
      TRUST_PROXY_HEADERS: "true",
    });
    assert.equal(trusted.headers["X-Forwarded-For"], "198.51.100.12, 10.0.0.2");
    assert.equal(trusted.headers["X-Request-Id"], "req-abc_123");

    // Malformed request-id replaced with clean generated ID
    const badReqId = buildUpstreamForwardingHeaders(
      new Headers({ "x-request-id": "bad header value with spaces!!" }),
      {},
    );
    assert.match(badReqId.requestId, /^[0-9a-f]{32}$/);
  });

  it("enforces UUID validation across all dynamic UUID BFF routes and includes React error boundaries", () => {
    const appDir = path.resolve(import.meta.dirname, "../src/app");
    const uuidRoutes = [
      "api/orders/[orderId]/route.ts",
      "api/orders/[orderId]/cancel/route.ts",
      "api/conversations/[conversationId]/route.ts",
      "api/conversations/[conversationId]/messages/route.ts",
      "api/conversations/[conversationId]/allergen-consent/route.ts",
      "api/profile/addresses/[addressId]/route.ts",
    ];
    for (const rel of uuidRoutes) {
      const src = fs.readFileSync(path.join(appDir, rel), "utf8");
      assert.match(src, /isValidUuid/, `${rel} must validate UUID parameters via isValidUuid`);
    }
    assert.equal(fs.existsSync(path.join(appDir, "error.tsx")), true);
    assert.equal(fs.existsSync(path.join(appDir, "global-error.tsx")), true);
  });
});
