import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  buildSecurityHeaders,
  checkBodyByteLimit,
  DEFAULT_CHAT_MAX_BODY_BYTES,
  DEFAULT_JSON_MAX_BODY_BYTES,
  evaluateSameOrigin,
  resolveSecureCookieFlag,
} from "../src/lib/bffSecurity.ts";
import { SSEStreamParser } from "../src/lib/sse.ts";

describe("F-21 BFF CSRF same-origin protection", () => {
  const prodEnv = {
    NODE_ENV: "production",
    APP_ORIGIN: "https://genie.twiggy.example",
  };

  it("allows matching canonical origin with same-origin Sec-Fetch-Site", () => {
    const headers = new Headers({
      host: "internal-frontend:3000",
      origin: "https://genie.twiggy.example",
      "sec-fetch-site": "same-origin",
    });
    const res = evaluateSameOrigin(headers, "http://internal-frontend:3000/api/cart", prodEnv);
    assert.equal(res.ok, true);
  });

  it("fails closed when Origin and Referer are both missing", () => {
    const headers = new Headers({
      host: "genie.twiggy.example",
    });
    const res = evaluateSameOrigin(headers, "https://genie.twiggy.example/api/cart", prodEnv);
    assert.equal(res.ok, false);
    if (!res.ok) {
      assert.equal(res.code, "CSRF_ORIGIN_MISMATCH");
      assert.equal(res.reason, "missing_origin_and_referer");
    }
  });

  it("rejects cross-scheme Origin (http vs https on same host)", () => {
    const headers = new Headers({
      host: "genie.twiggy.example",
      origin: "http://genie.twiggy.example",
    });
    const res = evaluateSameOrigin(headers, "https://genie.twiggy.example/api/cart", prodEnv);
    assert.equal(res.ok, false);
    if (!res.ok) {
      assert.equal(res.code, "CSRF_ORIGIN_MISMATCH");
      assert.equal(res.reason, "origin_mismatch");
    }
  });

  it("rejects cross-origin Origin, null Origin, and cross-site Sec-Fetch-Site", () => {
    const evilOrigin = evaluateSameOrigin(
      new Headers({ origin: "https://evil.attacker.example" }),
      "https://genie.twiggy.example/api/orders/123/cancel",
      prodEnv,
    );
    assert.equal(evilOrigin.ok, false);

    const nullOrigin = evaluateSameOrigin(
      new Headers({ origin: "null" }),
      "https://genie.twiggy.example/api/orders/123/cancel",
      prodEnv,
    );
    assert.equal(nullOrigin.ok, false);

    const crossSiteFetch = evaluateSameOrigin(
      new Headers({
        origin: "https://genie.twiggy.example",
        "sec-fetch-site": "cross-site",
      }),
      "https://genie.twiggy.example/api/orders/123/cancel",
      prodEnv,
    );
    assert.equal(crossSiteFetch.ok, false);
  });

  it("accepts matching Referer when Origin is omitted, and rejects mismatched Referer", () => {
    const okRef = evaluateSameOrigin(
      new Headers({
        referer: "https://genie.twiggy.example/genie",
        "sec-fetch-site": "same-origin",
      }),
      "https://genie.twiggy.example/api/cart",
      prodEnv,
    );
    assert.equal(okRef.ok, true);

    const badRef = evaluateSameOrigin(
      new Headers({
        referer: "http://genie.twiggy.example/genie",
      }),
      "https://genie.twiggy.example/api/cart",
      prodEnv,
    );
    assert.equal(badRef.ok, false);
  });

  it("fails closed in production when APP_ORIGIN is omitted", () => {
    const res = evaluateSameOrigin(
      new Headers({
        host: "genie.twiggy.example",
        origin: "https://genie.twiggy.example",
      }),
      "https://genie.twiggy.example/api/cart",
      { NODE_ENV: "production" },
    );
    assert.equal(res.ok, false);
    if (!res.ok) {
      assert.equal(res.reason, "missing_production_app_origin");
    }
  });
});

describe("F-21 secure cookie resolution behind trusted vs untrusted proxies", () => {
  it("ignores spoofed X-Forwarded-Proto when TRUST_PROXY_HEADERS is false", () => {
    const headers = new Headers({ "x-forwarded-proto": "https" });
    assert.equal(
      resolveSecureCookieFlag(headers, "http://localhost:3000/api/auth/login", {
        NODE_ENV: "development",
        TRUST_PROXY_HEADERS: "false",
      }),
      false,
    );
  });

  it("honors X-Forwarded-Proto when TRUST_PROXY_HEADERS is true", () => {
    const headers = new Headers({ "x-forwarded-proto": "https, http" });
    assert.equal(
      resolveSecureCookieFlag(headers, "http://internal:3000/api/auth/login", {
        NODE_ENV: "development",
        TRUST_PROXY_HEADERS: "true",
      }),
      true,
    );
  });

  it("derives secure flag from explicit APP_ORIGIN scheme and respects explicit COOKIE_SECURE", () => {
    const emptyHeaders = new Headers();
    assert.equal(
      resolveSecureCookieFlag(emptyHeaders, "http://internal:3000/api/auth/login", {
        NODE_ENV: "production",
        APP_ORIGIN: "https://genie.twiggy.example",
      }),
      true,
    );
    assert.equal(
      resolveSecureCookieFlag(emptyHeaders, "http://localhost:3000/api/auth/login", {
        NODE_ENV: "production",
        APP_ORIGIN: "http://localhost:3000",
      }),
      false,
    );
    assert.equal(
      resolveSecureCookieFlag(emptyHeaders, "http://localhost:3000/api/auth/login", {
        NODE_ENV: "production",
        APP_ORIGIN: "http://localhost:3000",
        COOKIE_SECURE: "true",
      }),
      true,
    );
  });
});

describe("F-22 security headers, body limits, and SSE heartbeat compatibility", () => {
  it("emits CSP, HSTS, X-Frame-Options, nosniff, Referrer-Policy, and Permissions-Policy", () => {
    const headerMap = new Map(buildSecurityHeaders().map((h) => [h.key, h.value]));
    assert.match(headerMap.get("Content-Security-Policy") || "", /default-src 'self'/);
    assert.match(headerMap.get("Content-Security-Policy") || "", /frame-ancestors 'none'/);
    assert.match(headerMap.get("Strict-Transport-Security") || "", /max-age=63072000/);
    assert.equal(headerMap.get("X-Frame-Options"), "DENY");
    assert.equal(headerMap.get("X-Content-Type-Options"), "nosniff");
    assert.equal(headerMap.get("Referrer-Policy"), "strict-origin-when-cross-origin");
    assert.ok(headerMap.has("Permissions-Policy"));
  });

  it("enforces bounded UTF-8 byte limits on JSON and chat payloads", () => {
    assert.equal(checkBodyByteLimit("hello", DEFAULT_JSON_MAX_BODY_BYTES).ok, true);
    const oversizedChat = checkBodyByteLimit("a".repeat(DEFAULT_CHAT_MAX_BODY_BYTES + 1), DEFAULT_CHAT_MAX_BODY_BYTES);
    assert.equal(oversizedChat.ok, false);
  });

  it("ignores SSE keepalive comment heartbeats cleanly (F-14 compatibility)", () => {
    const parser = new SSEStreamParser();
    const res = parser.feed(': keepalive\n\nevent: token\ndata: {"text":"Hi"}\n\n: keepalive\n\n');
    assert.equal(res.errors.length, 0);
    assert.equal(res.events.length, 1);
    assert.deepEqual(res.events[0], { event: "token", data: { text: "Hi" } });
  });
});
