import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";
import { buildValidatedPaginationQuery } from "@/lib/bffSecurity";

export async function GET(request: NextRequest) {
  const pagination = buildValidatedPaginationQuery(request.nextUrl.searchParams, {
    maxLimit: 100,
  });
  if (!pagination.ok) {
    return NextResponse.json(
      { error: { code: pagination.code, message: pagination.message } },
      { status: 422 },
    );
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/conversations${pagination.queryString}`,
    "GET",
  );
}

export async function POST(request: NextRequest) {
  return proxyAuthenticatedRequest(request, "/api/conversations", "POST");
}
