import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";

import {
  clearSessionCookie,
  getBackendBaseUrl,
  getUpstreamTimeoutMs,
  SESSION_COOKIE_NAME,
  verifySameOrigin,
} from "@/lib/bff";
import { buildUpstreamForwardingHeaders } from "@/lib/bffSecurity";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const csrfErr = verifySameOrigin(request);
  if (csrfErr) return csrfErr;

  const cookieStore = await cookies();
  const token = cookieStore.get(SESSION_COOKIE_NAME)?.value;
  const { headers: forwardingHeaders, requestId } = buildUpstreamForwardingHeaders(
    request.headers,
    process.env,
  );

  if (token) {
    // Best-effort server-side JWT revocation (F-08); log structured warning on failure (never log token).
    try {
      const upstream = await fetch(`${getBackendBaseUrl()}/api/auth/logout`, {
        method: "POST",
        headers: {
          ...forwardingHeaders,
          Authorization: `Bearer ${token}`,
        },
        cache: "no-store",
        signal: AbortSignal.timeout(getUpstreamTimeoutMs()),
      });
      if (!upstream.ok && upstream.status !== 401) {
        console.warn(
          JSON.stringify({
            event: "bff_logout_revocation_failed",
            request_id: requestId,
            upstream_status: upstream.status,
          }),
        );
      }
    } catch {
      console.warn(
        JSON.stringify({
          event: "bff_logout_revocation_unreachable",
          request_id: requestId,
        }),
      );
    }
  }

  await clearSessionCookie(request);
  return NextResponse.json(
    { logged_out: true },
    { status: 200, headers: { "X-Request-Id": requestId } },
  );
}
