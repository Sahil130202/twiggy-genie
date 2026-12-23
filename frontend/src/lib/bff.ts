import { cookies } from "next/headers";
import { NextRequest, NextResponse } from "next/server";

export const SESSION_COOKIE_NAME = "twiggy_access_token";

export function getBackendBaseUrl(): string {
  return (
    process.env.BACKEND_INTERNAL_URL ||
    process.env.NEXT_PUBLIC_API_URL ||
    "http://127.0.0.1:8000"
  ).replace(/\/+$/, "");
}

export function isSecureRequest(request: NextRequest): boolean {
  if (process.env.COOKIE_SECURE === "true") return true;
  if (process.env.COOKIE_SECURE === "false") return false;
  const forwardedProto = request.headers.get("x-forwarded-proto");
  if (forwardedProto) {
    return forwardedProto.split(",")[0].trim().toLowerCase() === "https";
  }
  return request.url.startsWith("https://");
}

export function verifySameOrigin(request: NextRequest): NextResponse | null {
  const origin = request.headers.get("origin");
  if (!origin) return null;
  const host = request.headers.get("host");
  if (!host) return null;
  try {
    const parsedOrigin = new URL(origin);
    if (parsedOrigin.host !== host) {
      return NextResponse.json(
        { error: { code: "CSRF_ORIGIN_MISMATCH", message: "Cross-origin mutation blocked." } },
        { status: 403 },
      );
    }
  } catch {
    return NextResponse.json(
      { error: { code: "CSRF_ORIGIN_MISMATCH", message: "Invalid request origin." } },
      { status: 403 },
    );
  }
  return null;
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
  method: "GET" | "POST" | "PUT" | "DELETE",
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
  if (method === "POST" || method === "PUT") {
    bodyText = await request.text();
  }

  try {
    const upstream = await fetch(`${getBackendBaseUrl()}${backendPath}`, {
      method,
      headers: {
        Authorization: `Bearer ${token}`,
        ...(bodyText !== undefined ? { "Content-Type": "application/json" } : {}),
      },
      body: bodyText,
      cache: "no-store",
    });

    const data = await upstream.json().catch(() => ({
      error: { code: "UPSTREAM_ERROR", message: "Unexpected backend response." },
    }));

    if (upstream.status === 401) {
      await clearSessionCookie(request);
    }

    return NextResponse.json(data, { status: upstream.status });
  } catch {
    return NextResponse.json(
      { error: { code: "BACKEND_UNAVAILABLE", message: "Backend service is unavailable." } },
      { status: 503 },
    );
  }
}
