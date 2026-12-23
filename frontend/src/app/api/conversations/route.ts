import { NextRequest } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";

export async function GET(request: NextRequest) {
  return proxyAuthenticatedRequest(request, "/api/conversations", "GET");
}

export async function POST(request: NextRequest) {
  return proxyAuthenticatedRequest(request, "/api/conversations", "POST");
}
