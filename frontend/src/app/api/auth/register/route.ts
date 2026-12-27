import { NextRequest, NextResponse } from "next/server";

import {
  getBackendBaseUrl,
  getMaxJsonBodyBytes,
  getUpstreamTimeoutMs,
  isTimeoutError,
  readBoundedBody,
  setSessionCookie,
  verifySameOrigin,
} from "@/lib/bff";
import { buildUpstreamForwardingHeaders } from "@/lib/bffSecurity";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const csrfErr = verifySameOrigin(request);
  if (csrfErr) return csrfErr;

  const bodyResult = await readBoundedBody(request, getMaxJsonBodyBytes());
  if (!bodyResult.ok) return bodyResult.response;

  const { headers: forwardingHeaders, requestId } = buildUpstreamForwardingHeaders(
    request.headers,
    process.env,
  );

  try {
    const upstream = await fetch(`${getBackendBaseUrl()}/api/auth/register`, {
      method: "POST",
      headers: {
        ...forwardingHeaders,
        "Content-Type": "application/json",
      },
      body: bodyResult.body,
      cache: "no-store",
      signal: AbortSignal.timeout(getUpstreamTimeoutMs()),
    });

    const responseRequestId = upstream.headers.get("x-request-id") || requestId;
    const data = await upstream.json().catch(() => ({
      error: { code: "UPSTREAM_ERROR", message: "Unexpected backend response." },
    }));

    if (!upstream.ok) {
      return NextResponse.json(data, {
        status: upstream.status,
        headers: { "X-Request-Id": responseRequestId },
      });
    }

    // Store JWT strictly in HttpOnly cookie; never return raw JWT to browser JS.
    await setSessionCookie(request, data.access_token, Number(data.expires_in) || 3600);
    return NextResponse.json(
      { user: data.user },
      { status: 201, headers: { "X-Request-Id": responseRequestId } },
    );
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
