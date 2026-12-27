import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";
import { isValidUuid } from "@/lib/bffSecurity";
import { isValidRestaurantId } from "@/lib/catalogActions";

export async function GET(
  request: NextRequest,
  context: { params: Promise<{ restaurantId: string }> },
) {
  const { restaurantId } = await context.params;
  if (!isValidRestaurantId(restaurantId)) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Invalid restaurant identifier." } },
      { status: 400 },
    );
  }
  const convId = request.nextUrl.searchParams.get("conversation_id");
  let querySuffix = "";
  if (convId !== null && convId !== "") {
    if (!isValidUuid(convId)) {
      return NextResponse.json(
        { error: { code: "VALIDATION_ERROR", message: "Invalid conversation identifier." } },
        { status: 422 },
      );
    }
    querySuffix = `?conversation_id=${encodeURIComponent(convId)}`;
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/restaurants/${encodeURIComponent(restaurantId)}/menu${querySuffix}`,
    "GET",
  );
}
