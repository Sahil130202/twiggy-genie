import { NextRequest } from "next/server";

import { proxyAuthenticatedSSEStream } from "@/lib/bff";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";
export const maxDuration = 60;

export async function POST(request: NextRequest) {
  return proxyAuthenticatedSSEStream(request, "/api/chat/stream");
}
