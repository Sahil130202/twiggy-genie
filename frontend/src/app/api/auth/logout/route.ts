import { NextRequest, NextResponse } from "next/server";

import { clearSessionCookie, verifySameOrigin } from "@/lib/bff";

export async function POST(request: NextRequest): Promise<NextResponse> {
  const csrfErr = verifySameOrigin(request);
  if (csrfErr) return csrfErr;

  await clearSessionCookie(request);
  return NextResponse.json({ logged_out: true }, { status: 200 });
}
