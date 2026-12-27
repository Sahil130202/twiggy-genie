import { NextRequest } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";

export async function POST(request: NextRequest) {
  return proxyAuthenticatedRequest(request, "/api/cart/remove-incompatible", "POST");
}
