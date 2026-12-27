import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";
import { isValidUuid } from "@/lib/bffSecurity";

export async function GET(request: NextRequest) {
  const convId = request.nextUrl.searchParams.get("conversation_id");
  if (convId !== null && convId !== "") {
    if (!isValidUuid(convId)) {
      return NextResponse.json(
        { error: { code: "VALIDATION_ERROR", message: "Invalid conversation identifier." } },
        { status: 422 },
      );
    }
    return proxyAuthenticatedRequest(
      request,
      `/api/cart?conversation_id=${encodeURIComponent(convId)}`,
      "GET",
    );
  }
  return proxyAuthenticatedRequest(request, "/api/cart", "GET");
}

export async function DELETE(request: NextRequest) {
  const rawVersion = request.nextUrl.searchParams.get("expected_version");
  if (rawVersion !== null && rawVersion !== "") {
    if (!/^(0|[1-9]\d*)$/.test(rawVersion)) {
      return NextResponse.json(
        { error: { code: "VALIDATION_ERROR", message: "expected_version must be a non-negative integer." } },
        { status: 422 },
      );
    }
    return proxyAuthenticatedRequest(
      request,
      `/api/cart?expected_version=${encodeURIComponent(rawVersion)}`,
      "DELETE",
    );
  }
  return proxyAuthenticatedRequest(request, "/api/cart", "DELETE");
}
