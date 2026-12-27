import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";
import { isValidUuid } from "@/lib/bffSecurity";

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ orderId: string }> },
) {
  const { orderId } = await context.params;
  if (!isValidUuid(orderId)) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Invalid order identifier." } },
      { status: 422 },
    );
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/orders/${encodeURIComponent(orderId)}/cancel`,
    "POST",
  );
}
