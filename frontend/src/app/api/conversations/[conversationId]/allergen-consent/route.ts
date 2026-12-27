import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";
import { isValidUuid } from "@/lib/bffSecurity";

export async function POST(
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
  return proxyAuthenticatedRequest(
    request,
    `/api/conversations/${encodeURIComponent(conversationId)}/allergen-consent`,
    "POST",
  );
}
