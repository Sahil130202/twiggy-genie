import { NextRequest } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ conversationId: string }> },
) {
  const { conversationId } = await context.params;
  return proxyAuthenticatedRequest(
    request,
    `/api/conversations/${encodeURIComponent(conversationId)}/messages`,
    "GET",
  );
}
