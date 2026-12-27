import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";
import { buildValidatedPaginationQuery, isValidUuid } from "@/lib/bffSecurity";

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ conversationId: string }> },
) {
  const { conversationId } = await context.params;
  if (!isValidUuid(conversationId)) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Invalid conversation identifier." } },
      { status: 422 },
    );
  }
  const pagination = buildValidatedPaginationQuery(request.nextUrl.searchParams, {
    maxLimit: 500,
  });
  if (!pagination.ok) {
    return NextResponse.json(
      { error: { code: pagination.code, message: pagination.message } },
      { status: 422 },
    );
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/conversations/${encodeURIComponent(conversationId)}/messages${pagination.queryString}`,
    "GET",
  );
}
