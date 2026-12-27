import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";

import {
  buildUpstreamForwardingHeaders,
  DEFAULT_CHAT_MAX_BODY_BYTES,
  DEFAULT_JSON_MAX_BODY_BYTES,
  DEFAULT_SSE_TIMEOUT_MS,
  DEFAULT_UPSTREAM_TIMEOUT_MS,
  evaluateSameOrigin,
  parsePositiveInt,
  resolveSecureCookieFlag,
} from "./bffSecurity";

export const SESSION_COOKIE_NAME = "twiggy_access_token";

export function getBackendBaseUrl(): string {
  return (
    process.env.BACKEND_INTERNAL_URL ||
    process.env.NEXT_PUBLIC_API_URL ||
    "http://127.0.0.1:8000"
  ).replace(/\/+$/, "");
}

export function getMaxJsonBodyBytes(): number {
  return parsePositiveInt(process.env.BFF_MAX_BODY_BYTES, DEFAULT_JSON_MAX_BODY_BYTES);
}

export function getMaxChatBodyBytes(): number {
  return parsePositiveInt(
    process.env.BFF_CHAT_MAX_BODY_BYTES,
    DEFAULT_CHAT_MAX_BODY_BYTES,
  );
}

export function getUpstreamTimeoutMs(): number {
  return parsePositiveInt(
    process.env.BFF_UPSTREAM_TIMEOUT_MS,
    DEFAULT_UPSTREAM_TIMEOUT_MS,
  );
}

export function getSseTimeoutMs(): number {
  return parsePositiveInt(process.env.BFF_SSE_TIMEOUT_MS, DEFAULT_SSE_TIMEOUT_MS);
}

export function isSecureRequest(request: NextRequest): boolean {
  return resolveSecureCookieFlag(request.headers, request.url, process.env);
}

export function verifySameOrigin(request: NextRequest): NextResponse | null {
  const result = evaluateSameOrigin(request.headers, request.url, process.env);
  if (!result.ok) {
    return NextResponse.json(
      { error: { code: result.code, message: result.message } },
      { status: 403 },
    );
  }
  return null;
}

export async function readBoundedBody(
  request: NextRequest,
  maxBytes: number,
): Promise<{ ok: true; body: string } | { ok: false; response: NextResponse }> {
  const contentLengthRaw = request.headers.get("content-length");
  if (contentLengthRaw !== null) {
    const parsedLength = Number.parseInt(contentLengthRaw.trim(), 10);
    if (!Number.isFinite(parsedLength) || parsedLength < 0) {
      return {
        ok: false,
        response: NextResponse.json(
          { error: { code: "INVALID_CONTENT_LENGTH", message: "Invalid Content-Length header." } },
          { status: 400 },
        ),
      };
    }
    if (parsedLength > maxBytes) {
      return {
        ok: false,
        response: NextResponse.json(
          {
            error: {
              code: "PAYLOAD_TOO_LARGE",
              message: `Request body exceeds maximum size of ${maxBytes} bytes.`,
            },
          },
          { status: 413 },
        ),
      };
    }
  }

  if (!request.body) {
    return { ok: true, body: "" };
  }

  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let totalBytes = 0;

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      if (!value) continue;
      totalBytes += value.byteLength;
      if (totalBytes > maxBytes) {
        await reader.cancel().catch(() => {});
        return {
          ok: false,
          response: NextResponse.json(
            {
              error: {
                code: "PAYLOAD_TOO_LARGE",
                message: `Request body exceeds maximum size of ${maxBytes} bytes.`,
              },
            },
            { status: 413 },
          ),
        };
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }

  const combined = new Uint8Array(totalBytes);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { ok: true, body: new TextDecoder("utf-8").decode(combined) };
}

export function isTimeoutError(err: unknown): boolean {
  return err instanceof Error && (err.name === "TimeoutError" || err.name === "AbortError");
}

export async function setSessionCookie(
  request: NextRequest,
  token: string,
  maxAgeSeconds: number,
): Promise<void> {
  const cookieStore = await cookies();
  cookieStore.set(SESSION_COOKIE_NAME, token, {
    httpOnly: true,
    sameSite: "lax",
    secure: isSecureRequest(request),
    path: "/",
    maxAge: maxAgeSeconds,
  });
}

export async function clearSessionCookie(request: NextRequest): Promise<void> {
  const cookieStore = await cookies();
  cookieStore.set(SESSION_COOKIE_NAME, "", {
    httpOnly: true,
    sameSite: "lax",
    secure: isSecureRequest(request),
    path: "/",
    maxAge: 0,
  });
}

export async function proxyAuthenticatedRequest(
  request: NextRequest,
  backendPath: string,
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE",
): Promise<NextResponse> {
  if (method !== "GET") {
    const csrfErr = verifySameOrigin(request);
    if (csrfErr) return csrfErr;
  }

  const cookieStore = await cookies();
  const token = cookieStore.get(SESSION_COOKIE_NAME)?.value;
  if (!token) {
    return NextResponse.json(
      { error: { code: "UNAUTHORIZED", message: "Authentication required." } },
      { status: 401 },
    );
  }

  let bodyText: string | undefined;
  if (method === "POST" || method === "PUT" || method === "PATCH") {
    const bodyResult = await readBoundedBody(request, getMaxJsonBodyBytes());
    if (!bodyResult.ok) return bodyResult.response;
    bodyText = bodyResult.body;
  }

  const { headers: forwardingHeaders, requestId } = buildUpstreamForwardingHeaders(
    request.headers,
    process.env,
  );

  try {
    const upstream = await fetch(`${getBackendBaseUrl()}${backendPath}`, {
      method,
      headers: {
        ...forwardingHeaders,
        Authorization: `Bearer ${token}`,
        ...(bodyText !== undefined && bodyText.length > 0
          ? { "Content-Type": "application/json" }
          : {}),
      },
      body: bodyText && bodyText.length > 0 ? bodyText : undefined,
      cache: "no-store",
      signal: AbortSignal.timeout(getUpstreamTimeoutMs()),
    });

    const responseRequestId = upstream.headers.get("x-request-id") || requestId;

    if (upstream.status === 401) {
      await clearSessionCookie(request);
    }

    if (upstream.status === 204) {
      return new NextResponse(null, {
        status: 204,
        headers: { "X-Request-Id": responseRequestId },
      });
    }

    const contentType = upstream.headers.get("content-type") || "";
    if (!contentType.includes("application/json")) {
      return NextResponse.json(
        {
          error: {
            code: "UPSTREAM_ERROR",
            message: "Unexpected non-JSON response from backend service.",
          },
        },
        {
          status: upstream.ok ? 502 : upstream.status,
          headers: { "X-Request-Id": responseRequestId },
        },
      );
    }

    let data: unknown;
    try {
      data = await upstream.json();
    } catch {
      return NextResponse.json(
        {
          error: {
            code: "UPSTREAM_ERROR",
            message: "Malformed JSON response from backend service.",
          },
        },
        {
          status: upstream.ok ? 502 : upstream.status,
          headers: { "X-Request-Id": responseRequestId },
        },
      );
    }

    return NextResponse.json(data, {
      status: upstream.status,
      headers: { "X-Request-Id": responseRequestId },
    });
  } catch (err) {
    if (isTimeoutError(err)) {
      return NextResponse.json(
        { error: { code: "GATEWAY_TIMEOUT", message: "Backend request timed out." } },
        { status: 504, headers: { "X-Request-Id": requestId } },
      );
    }
    return NextResponse.json(
      { error: { code: "BACKEND_UNAVAILABLE", message: "Backend service is unavailable." } },
      { status: 503, headers: { "X-Request-Id": requestId } },
    );
  }
}

export async function proxyAuthenticatedSSEStream(
  request: NextRequest,
  backendPath: string,
): Promise<Response> {
  const csrfErr = verifySameOrigin(request);
  if (csrfErr) return csrfErr;

  const cookieStore = await cookies();
  const token = cookieStore.get(SESSION_COOKIE_NAME)?.value;
  if (!token) {
    return NextResponse.json(
      { error: { code: "UNAUTHORIZED", message: "Authentication required." } },
      { status: 401 },
    );
  }

  const bodyResult = await readBoundedBody(request, getMaxChatBodyBytes());
  if (!bodyResult.ok) return bodyResult.response;
  const bodyText = bodyResult.body;

  const { headers: forwardingHeaders, requestId } = buildUpstreamForwardingHeaders(
    request.headers,
    process.env,
  );

  const combinedSignal = AbortSignal.any([
    request.signal,
    AbortSignal.timeout(getSseTimeoutMs()),
  ]);

  try {
    const upstream = await fetch(`${getBackendBaseUrl()}${backendPath}`, {
      method: "POST",
      headers: {
        ...forwardingHeaders,
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: bodyText,
      cache: "no-store",
      signal: combinedSignal,
    });

    const responseRequestId = upstream.headers.get("x-request-id") || requestId;

    if (upstream.status === 401) {
      await clearSessionCookie(request);
    }

    const contentType = upstream.headers.get("content-type") || "";
    if (!upstream.ok || !contentType.includes("text/event-stream") || !upstream.body) {
      const data = await upstream.json().catch(() => ({
        error: { code: "UPSTREAM_ERROR", message: "Unable to start chat stream." },
      }));
      return NextResponse.json(data, {
        status: upstream.status || 502,
        headers: { "X-Request-Id": responseRequestId },
      });
    }

    const headers = new Headers({
      "Content-Type": "text/event-stream; charset=utf-8",
      "Cache-Control": "no-cache, no-transform",
      Connection: "keep-alive",
      "X-Accel-Buffering": "no",
      "X-Request-Id": responseRequestId,
    });
    const convIdHeader = upstream.headers.get("x-conversation-id");
    if (convIdHeader) {
      headers.set("X-Conversation-Id", convIdHeader);
    }

    return new Response(upstream.body, {
      status: upstream.status,
      headers,
    });
  } catch (err) {
    if (request.signal.aborted) {
      return new Response(null, { status: 499 });
    }
    if (isTimeoutError(err)) {
      return NextResponse.json(
        { error: { code: "GATEWAY_TIMEOUT", message: "Chat stream timed out." } },
        { status: 504, headers: { "X-Request-Id": requestId } },
      );
    }
    return NextResponse.json(
      { error: { code: "BACKEND_UNAVAILABLE", message: "Backend service is unavailable." } },
      { status: 503, headers: { "X-Request-Id": requestId } },
    );
  }
}
