import { NextRequest } from "next/server";

import { proxyAuthenticatedSSEStream } from "@/lib/bff";

export const dynamic = "force-dynamic";
export const maxDuration = 120;

export async function POST(request: NextRequest) {
  return proxyAuthenticatedSSEStream(request, "/api/chat/stream");
}
