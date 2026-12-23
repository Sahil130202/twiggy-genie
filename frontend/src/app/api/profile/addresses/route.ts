import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";

export async function GET(request: NextRequest): Promise<NextResponse> {
  return proxyAuthenticatedRequest(request, "/api/profile/addresses", "GET");
}

export async function POST(request: NextRequest): Promise<NextResponse> {
  return proxyAuthenticatedRequest(request, "/api/profile/addresses", "POST");
}
