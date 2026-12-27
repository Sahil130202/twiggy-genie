/**
 * Pure, framework-agnostic BFF security helpers for CSRF verification,
 * trusted-proxy cookie flags, request body caps, and HTTP security headers
 * (Wave 2: F-21, F-22).
 */

export const DEFAULT_JSON_MAX_BODY_BYTES = 65_536; // 64 KB
export const DEFAULT_CHAT_MAX_BODY_BYTES = 16_384; // 16 KB
export const DEFAULT_UPSTREAM_TIMEOUT_MS = 15_000;
export const DEFAULT_SSE_TIMEOUT_MS = 120_000;

export interface BffSecurityEnv {
  NODE_ENV?: string;
  APP_ORIGIN?: string;
  COOKIE_SECURE?: string;
  TRUST_PROXY_HEADERS?: string;
  BFF_MAX_BODY_BYTES?: string;
  BFF_CHAT_MAX_BODY_BYTES?: string;
  BFF_UPSTREAM_TIMEOUT_MS?: string;
  BFF_SSE_TIMEOUT_MS?: string;
}

export type SameOriginResult =
  | { ok: true; expectedOrigin: string }
  | { ok: false; code: "CSRF_ORIGIN_MISMATCH"; message: string; reason: string };

export function parsePositiveInt(raw: string | undefined, fallback: number): number {
  if (!raw) return fallback;
  const parsed = Number.parseInt(raw.trim(), 10);
  if (!Number.isFinite(parsed) || parsed < 1) return fallback;
  return parsed;
}

function parseCanonicalOrigin(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed || trimmed.toLowerCase() === "null") return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return null;
    }
    return parsed.origin;
  } catch {
    return null;
  }
}

function resolveExpectedOrigin(
  headers: Headers,
  requestUrl: string,
  env: BffSecurityEnv,
): { ok: true; expectedOrigin: string } | { ok: false; reason: string } {
  const configuredOriginRaw = env.APP_ORIGIN?.trim();
  if (configuredOriginRaw) {
    const canonical = parseCanonicalOrigin(configuredOriginRaw);
    if (!canonical) {
      return { ok: false, reason: "invalid_app_origin_config" };
    }
    return { ok: true, expectedOrigin: canonical };
  }

  // In production, APP_ORIGIN must be explicitly configured (fail closed).
  if (env.NODE_ENV === "production") {
    return { ok: false, reason: "missing_production_app_origin" };
  }

  // Development fallback: derive canonical origin from request scheme + Host header.
  const host = headers.get("host")?.trim();
  if (!host) {
    return { ok: false, reason: "missing_host_header" };
  }

  let proto = requestUrl.startsWith("https://") ? "https" : "http";
  if (env.TRUST_PROXY_HEADERS === "true") {
    const forwardedProto = headers.get("x-forwarded-proto");
    if (forwardedProto) {
      const firstProto = forwardedProto.split(",")[0].trim().toLowerCase();
      if (firstProto === "http" || firstProto === "https") {
        proto = firstProto;
      }
    }
  }

  const derived = parseCanonicalOrigin(`${proto}://${host}`);
  if (!derived) {
    return { ok: false, reason: "invalid_derived_origin" };
  }
  return { ok: true, expectedOrigin: derived };
}

/**
 * Strict fail-closed CSRF check for mutating BFF requests (POST/PUT/PATCH/DELETE).
 *
 * Rules:
 * 1. Explicit `APP_ORIGIN` required in production; fails closed if missing/invalid.
 * 2. Rejects any `Sec-Fetch-Site` value other than `same-origin` when present.
 * 3. Validates exact canonical `origin` (scheme + hostname + port) from `Origin`,
 *    falling back to `Referer` origin only when `Origin` is absent.
 * 4. Fails closed (403) when both `Origin` and `Referer` are missing or invalid.
 */
export function evaluateSameOrigin(
  headers: Headers,
  requestUrl: string,
  env: BffSecurityEnv = process.env,
): SameOriginResult {
  const expected = resolveExpectedOrigin(headers, requestUrl, env);
  if (!expected.ok) {
    return {
      ok: false,
      code: "CSRF_ORIGIN_MISMATCH",
      message: "Cross-origin or unverified mutation blocked.",
      reason: expected.reason,
    };
  }

  const secFetchSite = headers.get("sec-fetch-site")?.trim().toLowerCase();
  if (secFetchSite && secFetchSite !== "same-origin") {
    return {
      ok: false,
      code: "CSRF_ORIGIN_MISMATCH",
      message: "Cross-site mutation blocked.",
      reason: `sec_fetch_site_${secFetchSite}`,
    };
  }

  const originHeader = headers.get("origin");
  if (originHeader !== null) {
    const parsedOrigin = parseCanonicalOrigin(originHeader);
    if (!parsedOrigin || parsedOrigin !== expected.expectedOrigin) {
      return {
        ok: false,
        code: "CSRF_ORIGIN_MISMATCH",
        message: "Cross-origin mutation blocked.",
        reason: parsedOrigin ? "origin_mismatch" : "invalid_origin_header",
      };
    }
    return { ok: true, expectedOrigin: expected.expectedOrigin };
  }

  const refererHeader = headers.get("referer");
  if (refererHeader !== null) {
    const parsedRefererOrigin = parseCanonicalOrigin(refererHeader);
    if (!parsedRefererOrigin || parsedRefererOrigin !== expected.expectedOrigin) {
      return {
        ok: false,
        code: "CSRF_ORIGIN_MISMATCH",
        message: "Cross-origin mutation blocked.",
        reason: parsedRefererOrigin ? "referer_mismatch" : "invalid_referer_header",
      };
    }
    return { ok: true, expectedOrigin: expected.expectedOrigin };
  }

  // Neither Origin nor Referer provided -> fail closed.
  return {
    ok: false,
    code: "CSRF_ORIGIN_MISMATCH",
    message: "Missing request origin on state-changing request.",
    reason: "missing_origin_and_referer",
  };
}

/**
 * Determine whether session cookies must carry the `Secure` attribute.
 *
 * Precedence:
 * 1. Explicit `COOKIE_SECURE=true` or `COOKIE_SECURE=false`.
 * 2. Canonical `APP_ORIGIN` scheme (`https:` -> true, `http:` -> false).
 * 3. `X-Forwarded-Proto` ONLY when `TRUST_PROXY_HEADERS=true`.
 * 4. Request URL scheme or default `true` in production when unconfigured.
 */
export function resolveSecureCookieFlag(
  headers: Headers,
  requestUrl: string,
  env: BffSecurityEnv = process.env,
): boolean {
  if (env.COOKIE_SECURE === "true") return true;
  if (env.COOKIE_SECURE === "false") return false;

  const configuredOrigin = env.APP_ORIGIN?.trim();
  if (configuredOrigin) {
    const canonical = parseCanonicalOrigin(configuredOrigin);
    if (canonical) {
      return canonical.startsWith("https://");
    }
  }

  if (env.TRUST_PROXY_HEADERS === "true") {
    const forwardedProto = headers.get("x-forwarded-proto");
    if (forwardedProto) {
      return forwardedProto.split(",")[0].trim().toLowerCase() === "https";
    }
  }

  if (requestUrl.startsWith("https://")) {
    return true;
  }
  return env.NODE_ENV === "production";
}

export function checkBodyByteLimit(
  bodyText: string,
  maxBytes: number,
): { ok: true; byteLength: number } | { ok: false; byteLength: number; maxBytes: number } {
  const byteLength = new TextEncoder().encode(bodyText).byteLength;
  if (byteLength > maxBytes) {
    return { ok: false, byteLength, maxBytes };
  }
  return { ok: true, byteLength };
}

export interface SecurityHeaderEntry {
  key: string;
  value: string;
}

export function buildSecurityHeaders(): SecurityHeaderEntry[] {
  return [
    {
      key: "Content-Security-Policy",
      value: [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "object-src 'none'",
      ].join("; "),
    },
    {
      key: "Strict-Transport-Security",
      value: "max-age=63072000; includeSubDomains; preload",
    },
    {
      key: "X-Frame-Options",
      value: "DENY",
    },
    {
      key: "X-Content-Type-Options",
      value: "nosniff",
    },
    {
      key: "Referrer-Policy",
      value: "strict-origin-when-cross-origin",
    },
    {
      key: "Permissions-Policy",
      value: "camera=(), microphone=(), geolocation=()",
    },
  ];
}

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const SAFE_REQUEST_ID_RE = /^[A-Za-z0-9._-]{1,64}$/;
const SAFE_IP_TOKEN_RE = /^[0-9a-fA-F:.]{2,45}$/;

export function isValidUuid(value: string): boolean {
  return UUID_RE.test(value.trim());
}

export type PaginationParseResult =
  | { ok: true; queryString: string }
  | { ok: false; code: "VALIDATION_ERROR"; message: string };

/**
 * Validate and serialize bounded `limit` & `offset` query params for BFF list routes (F-23).
 */
export function buildValidatedPaginationQuery(
  searchParams: URLSearchParams,
  options: { maxLimit: number; maxOffset?: number } = { maxLimit: 100 },
): PaginationParseResult {
  const maxLimit = options.maxLimit;
  const maxOffset = options.maxOffset ?? 100_000;
  const out = new URLSearchParams();

  const rawLimit = searchParams.get("limit");
  if (rawLimit !== null && rawLimit !== "") {
    if (!/^\d+$/.test(rawLimit)) {
      return {
        ok: false,
        code: "VALIDATION_ERROR",
        message: `limit must be an integer between 1 and ${maxLimit}.`,
      };
    }
    const parsed = Number.parseInt(rawLimit, 10);
    if (!Number.isFinite(parsed) || parsed < 1 || parsed > maxLimit) {
      return {
        ok: false,
        code: "VALIDATION_ERROR",
        message: `limit must be an integer between 1 and ${maxLimit}.`,
      };
    }
    out.set("limit", String(parsed));
  }

  const rawOffset = searchParams.get("offset");
  if (rawOffset !== null && rawOffset !== "") {
    if (!/^\d+$/.test(rawOffset)) {
      return {
        ok: false,
        code: "VALIDATION_ERROR",
        message: `offset must be an integer between 0 and ${maxOffset}.`,
      };
    }
    const parsed = Number.parseInt(rawOffset, 10);
    if (!Number.isFinite(parsed) || parsed < 0 || parsed > maxOffset) {
      return {
        ok: false,
        code: "VALIDATION_ERROR",
        message: `offset must be an integer between 0 and ${maxOffset}.`,
      };
    }
    out.set("offset", String(parsed));
  }

  const serialized = out.toString();
  return { ok: true, queryString: serialized ? `?${serialized}` : "" };
}

/**
 * Construct safe upstream forwarding headers (`X-Request-Id` and trusted-proxy-only `X-Forwarded-For`) (F-23).
 *
 * Security invariants:
 * - Never trusts or forwards arbitrary incoming `X-Forwarded-For` unless `TRUST_PROXY_HEADERS === "true"`.
 * - Strips invalid/non-IP tokens and newlines to prevent header injection.
 * - Always attaches a clean `X-Request-Id` for end-to-end correlation.
 */
export function buildUpstreamForwardingHeaders(
  incomingHeaders: Headers,
  env: BffSecurityEnv = process.env,
): { headers: Record<string, string>; requestId: string } {
  const rawReqId = incomingHeaders.get("x-request-id")?.trim() || "";
  const requestId = SAFE_REQUEST_ID_RE.test(rawReqId)
    ? rawReqId
    : crypto.randomUUID().replace(/-/g, "");

  const out: Record<string, string> = {
    "X-Request-Id": requestId,
  };

  if (env.TRUST_PROXY_HEADERS === "true") {
    const rawXff = incomingHeaders.get("x-forwarded-for") || "";
    const validHops = rawXff
      .split(",")
      .map((part) => part.trim())
      .filter((part) => SAFE_IP_TOKEN_RE.test(part));

    if (validHops.length > 0) {
      out["X-Forwarded-For"] = validHops.join(", ");
    } else {
      const realIp = incomingHeaders.get("x-real-ip")?.trim() || "";
      if (SAFE_IP_TOKEN_RE.test(realIp)) {
        out["X-Forwarded-For"] = realIp;
      }
    }
  }

  return { headers: out, requestId };
}
