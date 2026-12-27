import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";
import { isValidDishId } from "@/lib/catalogActions";

export async function PATCH(
  request: NextRequest,
  context: { params: Promise<{ dishId: string }> },
) {
  const { dishId } = await context.params;
  if (!isValidDishId(dishId)) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Invalid dish identifier." } },
      { status: 422 },
    );
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/cart/items/${encodeURIComponent(dishId)}`,
    "PATCH",
  );
}

export async function DELETE(
  request: NextRequest,
  context: { params: Promise<{ dishId: string }> },
) {
  const { dishId } = await context.params;
  if (!isValidDishId(dishId)) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Invalid dish identifier." } },
      { status: 422 },
    );
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/cart/items/${encodeURIComponent(dishId)}`,
    "DELETE",
  );
}
