import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";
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
  return proxyAuthenticatedRequest(
    request,
    `/api/restaurants/${encodeURIComponent(restaurantId)}/menu`,
    "GET",
  );
}
