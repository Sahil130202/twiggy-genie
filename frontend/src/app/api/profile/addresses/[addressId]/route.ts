import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";
import { isValidUuid } from "@/lib/bffSecurity";

export async function PUT(
  request: NextRequest,
  context: { params: Promise<{ addressId: string }> },
): Promise<NextResponse> {
  const { addressId } = await context.params;
  if (!isValidUuid(addressId)) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Invalid address identifier." } },
      { status: 422 },
    );
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/profile/addresses/${encodeURIComponent(addressId)}`,
    "PUT",
  );
}

export async function DELETE(
  request: NextRequest,
  context: { params: Promise<{ addressId: string }> },
): Promise<NextResponse> {
  const { addressId } = await context.params;
  if (!isValidUuid(addressId)) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Invalid address identifier." } },
      { status: 422 },
    );
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/profile/addresses/${encodeURIComponent(addressId)}`,
    "DELETE",
  );
}
