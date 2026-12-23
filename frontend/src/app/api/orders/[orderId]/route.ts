import { NextRequest } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ orderId: string }> },
) {
  const { orderId } = await context.params;
  return proxyAuthenticatedRequest(
    request,
    `/api/orders/${encodeURIComponent(orderId)}`,
    "GET",
  );
}
