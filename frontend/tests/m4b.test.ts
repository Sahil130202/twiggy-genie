import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import {
  consumeSSEStream,
  SSEStreamParser,
  SUPPORTED_SSE_EVENTS,
  type ParsedSSEEvent,
  type SSEParseError,
} from "../src/lib/sse.ts";
import {
  buildConfirmationMessage,
  describeToolResult,
  describeToolStart,
  formatCurrencyInr,
  isConfirmationExpired,
  safetyBadgeForAllergenStatus,
  sanitizeForDisplay,
} from "../src/lib/toolFormatters.ts";

const SRC_DIR = path.resolve(import.meta.dirname, "../src");

function walkFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...walkFiles(full));
    } else if (/\.(ts|tsx)$/.test(entry.name)) {
      out.push(full);
    }
  }
  return out;
}

describe("SSEStreamParser", () => {
  it("handles fragmented chunks, CRLF/LF line endings, and multiple events in one chunk", () => {
    const parser = new SSEStreamParser();

    const r1 = parser.feed('event: tok');
    assert.equal(r1.events.length, 0);
    assert.equal(r1.errors.length, 0);

    const r2 = parser.feed('en\r\ndata: {"text":"Hello "}\r\n\r\nevent: token\n');
    assert.equal(r2.events.length, 1);
    assert.deepEqual(r2.events[0], { event: "token", data: { text: "Hello " } });

    const r3 = parser.feed(
      'data: {"text":"world!"}\n\n' +
        'event: tool_call\ndata: {"tool_call_id":"c1","tool_name":"view_cart","arguments":{}}\n\n' +
        'event: done\ndata: {"status":"completed"}\n\n',
    );
    assert.equal(r3.events.length, 3);
    assert.deepEqual(
      r3.events.map((e) => e.event),
      ["token", "tool_call", "done"],
    );
    assert.equal(r3.events[0].data.text, "world!");
  });

  it("reports malformed JSON without throwing or dropping subsequent valid events", () => {
    const parser = new SSEStreamParser();
    const res = parser.feed(
      "event: token\ndata: {not valid json}\n\n" +
        'event: token\ndata: {"text":"ok"}\n\n',
    );
    assert.equal(res.errors.length, 1);
    assert.equal(res.errors[0].rawEvent, "token");
    assert.equal(res.events.length, 1);
    assert.equal(res.events[0].data.text, "ok");
  });

  it("supports all nine M4A SSE event names in stream order via consumeSSEStream", async () => {
    const streamPayload = SUPPORTED_SSE_EVENTS.map(
      (ev, i) => `event: ${ev}\ndata: {"seq":${i}}\n\n`,
    ).join("");
    const encoder = new TextEncoder();
    const bytes = encoder.encode(streamPayload);

    // Emit deliberately fragmented 7-byte slices
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        for (let i = 0; i < bytes.length; i += 7) {
          controller.enqueue(bytes.slice(i, i + 7));
        }
        controller.close();
      },
    });

    const received: ParsedSSEEvent[] = [];
    const errors: SSEParseError[] = [];
    await consumeSSEStream(body, {
      onEvent: (ev) => received.push(ev),
      onParseError: (err) => errors.push(err),
    });

    assert.equal(errors.length, 0);
    assert.deepEqual(
      received.map((e) => e.event),
      [...SUPPORTED_SSE_EVENTS],
    );
  });

  it("stops reading cleanly when AbortSignal is cancelled", async () => {
    const controller = new AbortController();
    const body = new ReadableStream<Uint8Array>({
      start(c) {
        c.enqueue(new TextEncoder().encode('event: token\ndata: {"text":"a"}\n\n'));
      },
    });
    const received: ParsedSSEEvent[] = [];
    await consumeSSEStream(
      body,
      {
        onEvent: (ev) => {
          received.push(ev);
          controller.abort();
        },
      },
      controller.signal,
    );
    assert.equal(received.length, 1);
  });
});

describe("Tool formatters, redaction, and confirmation rules", () => {
  it("formats currency, tool descriptions, and safety badges accurately", () => {
    assert.equal(formatCurrencyInr(2415), "₹2,415");
    assert.equal(formatCurrencyInr(null), "—");
    assert.match(describeToolStart("search_restaurants", { city: "Pune" }), /Pune/);
    assert.match(
      describeToolResult("add_to_cart", true, "REQUEST_BUDGET_EXCEEDED"),
      /spending limit/i,
    );
    assert.match(
      describeToolResult("add_to_cart", true, "ALLERGEN_UNVERIFIABLE"),
      /cannot be verified/i,
    );
    assert.equal(safetyBadgeForAllergenStatus("unverifiable").label, "Allergen unverifiable");
    assert.equal(safetyBadgeForAllergenStatus("blocked").label, "Allergen blocked");
    assert.equal(safetyBadgeForAllergenStatus("safe").label, "Allergen check passed");
  });

  it("strips snapshot hashes, API keys, and JWTs before rendering details", () => {
    const sanitized = sanitizeForDisplay({
      dish_id: "D0001",
      cart_snapshot_hash: "abc123secret",
      authorization: "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
      nested: {
        api_key: "AIzaSySecretKey1234567890123456",
        note: "Bearer eyJhbGciOiJIUzI1NiJ9.aaa.bbb leaked",
      },
    }) as Record<string, unknown>;

    assert.equal("cart_snapshot_hash" in sanitized, false);
    assert.equal("authorization" in sanitized, false);
    const nested = sanitized.nested as Record<string, unknown>;
    assert.equal("api_key" in nested, false);
    assert.equal(String(nested.note).includes("eyJ"), false);
  });

  it("builds explicit confirmation chat messages and detects expired previews", () => {
    const stdMsg = buildConfirmationMessage({
      requiresHighValueAck: false,
      requiresBudgetOverrideAck: false,
      highValueChecked: false,
      budgetOverrideChecked: false,
      grandTotalInr: 368,
    });
    assert.match(stdMsg, /confirm/i);
    assert.doesNotMatch(stdMsg, /high-value/i);

    const bothMsg = buildConfirmationMessage({
      requiresHighValueAck: true,
      requiresBudgetOverrideAck: true,
      highValueChecked: true,
      budgetOverrideChecked: true,
      grandTotalInr: 2415,
    });
    assert.match(bothMsg, /high-value/i);
    assert.match(bothMsg, /2,415/);
    assert.match(bothMsg, /profile budget/i);

    assert.equal(isConfirmationExpired("2020-01-01T00:00:00Z", Date.now()), true);
    assert.equal(isConfirmationExpired("2099-01-01T00:00:00Z", Date.now()), false);
  });
});

describe("Frontend security invariants", () => {
  it("never stores JWTs in localStorage/sessionStorage or calls POST /api/orders directly", () => {
    const files = walkFiles(SRC_DIR);
    assert.ok(files.length > 0);

    for (const file of files) {
      const content = fs.readFileSync(file, "utf-8");
      const rel = path.relative(SRC_DIR, file);

      // No browser token storage in localStorage or sessionStorage
      assert.doesNotMatch(content, /localStorage\.(setItem|getItem)\([^)]*(token|jwt|auth)/i, rel);
      assert.doesNotMatch(content, /sessionStorage\.(setItem|getItem)\([^)]*(token|jwt|auth)/i, rel);

      // No direct POST /api/orders placement anywhere in client code
      if (rel.startsWith("components/") || rel.startsWith("app/genie/")) {
        assert.doesNotMatch(content, /fetch\(["'`]\/api\/orders["'`]\s*,\s*\{[^}]*POST/i, rel);
        assert.doesNotMatch(content, /\/mcp/, rel);
      }
    }

    // Confirm BFF intentionally does NOT expose POST /api/orders
    const ordersBff = fs.readFileSync(path.join(SRC_DIR, "app/api/orders/route.ts"), "utf-8");
    assert.doesNotMatch(ordersBff, /export\s+async\s+function\s+POST/);
  });
});
