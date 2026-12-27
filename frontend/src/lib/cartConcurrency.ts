/**
 * Pure, framework-free optimistic concurrency helpers for cart mutations (Wave 4A.1).
 *
 * Security & UX invariants:
 * - Propagates authoritative `cart.version` as `expected_version` when loaded,
 *   and omits it only when cart state has not loaded yet (never invents a version).
 * - Detects structured `409 CART_VERSION_CONFLICT` responses.
 * - On conflict: NEVER blindly retries or overwrites the competing tab's change;
 *   refreshes authoritative cart state from `GET /api/cart` and reports recovery
 *   failure honestly if the refresh itself fails (no false success).
 */

const DISH_ID_RE = /^D\d{1,6}$/;

export const CART_CONFLICT_REFRESHED_MESSAGE =
  "Your cart was updated in another tab or session. We refreshed your cart with the latest items—please review before trying again.";

export const CART_CONFLICT_REFRESH_FAILED_MESSAGE =
  "Your cart was updated in another tab or session, and we could not refresh the latest cart right now. Please click Refresh before trying again.";

export interface CartApiErrorLike {
  error?: {
    code?: string;
    message?: string;
    details?: Record<string, unknown>;
  };
}

export interface CartResponseLike {
  version: number;
}

export interface CartMutationResponseLike {
  status: number;
  ok: boolean;
  json(): Promise<unknown>;
}

export type CartMutationOutcome<TCart extends CartResponseLike> =
  | { status: "ok"; cart: TCart }
  | { status: "unauthorized" }
  | { status: "conflict_refreshed"; cart: TCart; message: string }
  | { status: "conflict_refresh_failed"; message: string }
  | { status: "error"; httpStatus: number; code: string | null; payload: CartApiErrorLike | null }
  | { status: "network_error" };

export function getCartExpectedVersion(
  cart: { version?: unknown } | null | undefined,
): number | undefined {
  if (!cart || typeof cart.version !== "number") {
    return undefined;
  }
  if (!Number.isInteger(cart.version) || cart.version < 0) {
    return undefined;
  }
  return cart.version;
}

export function isCartVersionConflict(
  httpStatus: number,
  payload: CartApiErrorLike | null | undefined,
): boolean {
  return httpStatus === 409 && payload?.error?.code === "CART_VERSION_CONFLICT";
}

export function buildRemoveCartItemPath(
  dishId: string,
  expectedVersion?: number | null,
): string {
  const cleaned = dishId.trim();
  if (!DISH_ID_RE.test(cleaned)) {
    throw new Error("Invalid dish identifier.");
  }
  const base = `/api/cart/items/${encodeURIComponent(cleaned)}`;
  if (
    typeof expectedVersion === "number" &&
    Number.isInteger(expectedVersion) &&
    expectedVersion >= 0
  ) {
    return `${base}?expected_version=${encodeURIComponent(String(expectedVersion))}`;
  }
  return base;
}

export function buildClearCartPath(expectedVersion?: number | null): string {
  if (
    typeof expectedVersion === "number" &&
    Number.isInteger(expectedVersion) &&
    expectedVersion >= 0
  ) {
    return `/api/cart?expected_version=${encodeURIComponent(String(expectedVersion))}`;
  }
  return "/api/cart";
}

export function buildRemoveIncompatiblePayload(params: {
  conversationId?: string | null;
  expectedVersion?: number | null;
}): { conversation_id?: string | null; expected_version?: number } {
  const payload: { conversation_id?: string | null; expected_version?: number } = {};
  if (params.conversationId) {
    payload.conversation_id = params.conversationId;
  }
  if (
    typeof params.expectedVersion === "number" &&
    Number.isInteger(params.expectedVersion) &&
    params.expectedVersion >= 0
  ) {
    payload.expected_version = params.expectedVersion;
  }
  return payload;
}

export async function executeCartMutationWithConflictRecovery<
  TCart extends CartResponseLike,
>(params: {
  mutate: () => Promise<CartMutationResponseLike>;
  refreshAuthoritativeCart: () => Promise<
    { status: "ok"; cart: TCart } | { status: "unauthorized" } | { status: "error" }
  >;
}): Promise<CartMutationOutcome<TCart>> {
  let response: CartMutationResponseLike;
  try {
    response = await params.mutate();
  } catch {
    return { status: "network_error" };
  }

  if (response.status === 401) {
    return { status: "unauthorized" };
  }

  if (response.ok) {
    try {
      const updatedCart = (await response.json()) as TCart;
      return { status: "ok", cart: updatedCart };
    } catch {
      return { status: "network_error" };
    }
  }

  const errPayload = (await response.json().catch(() => null)) as CartApiErrorLike | null;
  if (isCartVersionConflict(response.status, errPayload)) {
    // Never blindly retry or overwrite the competing tab's change: refresh authoritative cart state.
    const refreshed = await params.refreshAuthoritativeCart();
    if (refreshed.status === "unauthorized") {
      return { status: "unauthorized" };
    }
    if (refreshed.status === "ok") {
      return {
        status: "conflict_refreshed",
        cart: refreshed.cart,
        message: CART_CONFLICT_REFRESHED_MESSAGE,
      };
    }
    return {
      status: "conflict_refresh_failed",
      message: CART_CONFLICT_REFRESH_FAILED_MESSAGE,
    };
  }

  return {
    status: "error",
    httpStatus: response.status,
    code: errPayload?.error?.code ?? null,
    payload: errPayload,
  };
}
