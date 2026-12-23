import { NextRequest, NextResponse } from "next/server";

import { proxyAuthenticatedRequest } from "@/lib/bff";

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export async function PUT(
  request: NextRequest,
  context: { params: Promise<{ addressId: string }> },
): Promise<NextResponse> {
  const { addressId } = await context.params;
  if (!UUID_RE.test(addressId)) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Invalid address identifier." } },
      { status: 422 },
    );
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/profile/addresses/${addressId}`,
    "PUT",
  );
}

export async function DELETE(
  request: NextRequest,
  context: { params: Promise<{ addressId: string }> },
): Promise<NextResponse> {
  const { addressId } = await context.params;
  if (!UUID_RE.test(addressId)) {
    return NextResponse.json(
      { error: { code: "VALIDATION_ERROR", message: "Invalid address identifier." } },
      { status: 422 },
    );
  }
  return proxyAuthenticatedRequest(
    request,
    `/api/profile/addresses/${addressId}`,
    "DELETE",
  );
}
