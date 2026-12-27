/**
 * Pure, framework-free structured UI action builders for catalog cards (F-12).
 *
 * Security invariants:
 * - Never interpolates untrusted restaurant/dish names or internal IDs into
 *   free-text `role="user"` chat prompts.
 * - Never sends a browser-supplied `max_total_inr` as authoritative; passes only
 *   the structured `dish_id`, `quantity`, and optional `conversation_id` so the
 *   backend enforces persisted server-side caps and M5 guardrails.
 */

const RESTAURANT_ID_RE = /^R\d{1,6}$/;
const DISH_ID_RE = /^D\d{1,6}$/;

export interface AddCartItemActionPayload {
  dish_id: string;
  quantity: number;
  replace_cart?: boolean;
  conversation_id?: string;
  expected_version?: number;
}

export function isValidRestaurantId(restaurantId: string): boolean {
  return RESTAURANT_ID_RE.test(restaurantId.trim());
}

export function isValidDishId(dishId: string): boolean {
  return DISH_ID_RE.test(dishId.trim());
}

export function buildMenuFetchPath(restaurantId: string): string {
  const cleaned = restaurantId.trim();
  if (!isValidRestaurantId(cleaned)) {
    throw new Error("Invalid restaurant identifier.");
  }
  return `/api/restaurants/${encodeURIComponent(cleaned)}/menu`;
}

export function buildAddDishActionPayload(params: {
  dishId: string;
  conversationId?: string | null;
  quantity?: number;
  replaceCart?: boolean;
  expectedVersion?: number | null;
}): AddCartItemActionPayload {
  const cleanedDishId = params.dishId.trim();
  if (!isValidDishId(cleanedDishId)) {
    throw new Error("Invalid dish identifier.");
  }
  const qty = Number.isInteger(params.quantity) ? (params.quantity as number) : 1;
  if (qty < 1 || qty > 50) {
    throw new Error("Quantity must be between 1 and 50.");
  }

  const payload: AddCartItemActionPayload = {
    dish_id: cleanedDishId,
    quantity: qty,
  };
  if (params.replaceCart) {
    payload.replace_cart = true;
  }
  const cid = params.conversationId?.trim();
  if (cid) {
    payload.conversation_id = cid;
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
