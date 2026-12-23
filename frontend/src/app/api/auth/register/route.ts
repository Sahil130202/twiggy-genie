import { NextRequest, NextResponse } from "next/server";

import { getBackendBaseUrl, setSessionCookie, verifySameOrigin } from "@/lib/bff";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const csrfErr = verifySameOrigin(request);
  if (csrfErr) return csrfErr;

  const body = await request.text();
  try {
    const upstream = await fetch(`${getBackendBaseUrl()}/api/auth/register`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
      cache: "no-store",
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
  } catch {
    return NextResponse.json(
      { error: { code: "BACKEND_UNAVAILABLE", message: "Backend service is unavailable." } },
      { status: 503 },
    );
  }
}
