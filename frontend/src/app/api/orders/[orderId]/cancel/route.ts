import { NextRequest } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";

export async function POST(
  request: NextRequest,
  context: { params: Promise<{ orderId: string }> },
) {
  const { orderId } = await context.params;
  return proxyAuthenticatedRequest(
    request,
    `/api/orders/${encodeURIComponent(orderId)}/cancel`,
    "POST",
  );
}
