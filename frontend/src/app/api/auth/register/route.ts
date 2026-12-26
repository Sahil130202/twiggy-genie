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

export async function POST(request: NextRequest): Promise<NextResponse> {
  const csrfErr = verifySameOrigin(request);
  if (csrfErr) return csrfErr;

  const bodyResult = await readBoundedBody(request, getMaxJsonBodyBytes());
  if (!bodyResult.ok) return bodyResult.response;

  try {
    const upstream = await fetch(`${getBackendBaseUrl()}/api/auth/register`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: bodyResult.body,
      cache: "no-store",
      signal: AbortSignal.timeout(getUpstreamTimeoutMs()),
    });

    const data = await upstream.json().catch(() => ({
      error: { code: "UPSTREAM_ERROR", message: "Unexpected backend response." },
    }));

    if (!upstream.ok) {
      return NextResponse.json(data, { status: upstream.status });
    }

    // Store JWT strictly in HttpOnly cookie; never return raw JWT to browser JS.
    await setSessionCookie(request, data.access_token, Number(data.expires_in) || 3600);
    return NextResponse.json({ user: data.user }, { status: 201 });
  } catch (err) {
    if (isTimeoutError(err)) {
      return NextResponse.json(
        { error: { code: "GATEWAY_TIMEOUT", message: "Backend request timed out." } },
        { status: 504 },
      );
    }
    return NextResponse.json(
      { error: { code: "BACKEND_UNAVAILABLE", message: "Backend service is unavailable." } },
      { status: 503 },
    );
  }
}
