const SENSITIVE_KEY_FRAGMENTS = [
  "token",
  "authorization",
  "bearer",
  "password",
  "secret",
  "api_key",
  "apikey",
  "cookie",
  "snapshot_hash",
  "cart_snapshot_hash",
];

const REDACT_TEXT_PATTERNS: RegExp[] = [
  /\bBearer\s+[A-Za-z0-9\-._~+/]+=*/gi,
  /\beyJ[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\b/g,
  /\bAIza[0-9A-Za-z\-_]{16,}\b/g,
  /\bsk-(?:proj-|ant-)?[0-9A-Za-z\-_]{12,}\b/g,
];

export function formatCurrencyInr(amount: number | null | undefined): string {
  if (typeof amount !== "number" || !Number.isFinite(amount)) return "—";
  return `₹${amount.toLocaleString("en-IN")}`;
}

export function sanitizeForDisplay(value: unknown, depth = 0): unknown {
  if (depth > 4) return "[nested]";
  if (typeof value === "string") {
    let clean = value;
    for (const pattern of REDACT_TEXT_PATTERNS) {
      clean = clean.replace(pattern, "[REDACTED]");
    }
    return clean;
  }
  if (Array.isArray(value)) {
    return value.slice(0, 30).map((item) => sanitizeForDisplay(item, depth + 1));
  }
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, val] of Object.entries(value as Record<string, unknown>)) {
      const lowered = key.toLowerCase();
      if (SENSITIVE_KEY_FRAGMENTS.some((frag) => lowered.includes(frag))) {
        continue;
      }
      out[key] = sanitizeForDisplay(val, depth + 1);
    }
    return out;
  }
  return value;
}

export function describeToolStart(
  toolName: string,
  args?: Record<string, unknown>,
): string {
  switch (toolName) {
    case "search_restaurants": {
      const city = typeof args?.city === "string" ? ` in ${args.city}` : "";
      const cuisine = typeof args?.cuisine === "string" ? `${args.cuisine} ` : "";
      return `Searching ${cuisine}restaurants${city}...`;
    }
    case "get_menu": {
      const rid = typeof args?.restaurant_id === "string" ? ` (${args.restaurant_id})` : "";
      return `Checking menu${rid}...`;
    }
    case "add_to_cart": {
      const dishId = typeof args?.dish_id === "string" ? args.dish_id : "item";
      const qty = typeof args?.quantity === "number" ? args.quantity : 1;
      return `Adding ${qty}× ${dishId} to cart...`;
    }
    case "view_cart":
      return "Checking your cart...";
    case "preview_order":
      return "Preparing your order preview...";
    case "place_order":
      return "Verifying confirmation and placing order...";
    case "track_order":
      return "Checking order status...";
    case "cancel_order":
      return "Requesting order cancellation...";
    default:
      return `Running ${toolName}...`;
  }
}

export function describeToolResult(
  toolName: string,
  isError: boolean,
  errorCode: string | null | undefined,
  payload?: Record<string, unknown>,
): string {
  if (isError) {
    switch (errorCode) {
      case "REQUEST_BUDGET_EXCEEDED":
        return "Blocked: exceeds your active request spending limit.";
      case "ALLERGEN_BLOCKED":
        return "Blocked: dish contains an allergen in your profile.";
      case "ALLERGEN_UNVERIFIABLE":
        return "Blocked: allergen safety cannot be verified for this dish.";
      case "DIET_BLOCKED":
        return "Blocked: dish does not match your dietary preference.";
      case "JAIN_COMPATIBILITY_UNCERTAIN":
        return "Blocked: Jain compatibility is uncertain for this dish.";
      case "RESTAURANT_CLOSED":
        return "Blocked: restaurant is currently closed.";
      case "DISH_UNAVAILABLE":
        return "Blocked: dish is currently unavailable.";
      case "DIFFERENT_RESTAURANT_IN_CART":
        return "Cart already has items from another restaurant.";
      case "CONFIRMATION_SAME_TURN_BLOCKED":
        return "Waiting for your explicit confirmation before placing order.";
      case "CONFIRMATION_AMBIGUOUS":
        return "Waiting for unambiguous confirmation before placing order.";
      case "HIGH_VALUE_ACK_REQUIRED":
        return "Explicit high-value order acknowledgment required (> ₹2,000).";
      case "BUDGET_OVERRIDE_ACK_REQUIRED":
      case "BUDGET_EXCEEDED_ACK_REQUIRED":
        return "Explicit profile-budget override acknowledgment required.";
      case "CONFIRMATION_EXPIRED":
        return "Preview expired. Please review a fresh order preview.";
      case "CART_MODIFIED_SINCE_PREVIEW":
        return "Cart changed after preview. Please preview again.";
      case "ORDER_NOT_CANCELLABLE":
        return "Order can no longer be cancelled.";
      default:
        return errorCode ? `Stopped (${errorCode}).` : "Tool action could not complete.";
    }
  }

  switch (toolName) {
    case "search_restaurants": {
      const list = Array.isArray(payload?.restaurants) ? payload.restaurants : [];
      const count = typeof payload?.total === "number" ? payload.total : list.length;
      return `Found ${count} matching ${count === 1 ? "restaurant" : "restaurants"}.`;
    }
    case "get_menu": {
      const restaurant = payload?.restaurant as Record<string, unknown> | undefined;
      const name = typeof restaurant?.name === "string" ? restaurant.name : "restaurant";
      const dishes = Array.isArray(payload?.dishes) ? payload.dishes : [];
      return `Loaded ${dishes.length} dishes from ${name}.`;
    }
    case "add_to_cart": {
      const total = typeof payload?.grand_total_inr === "number" ? payload.grand_total_inr : null;
      return total !== null
        ? `Updated cart (${formatCurrencyInr(total)}).`
        : "Added item to cart.";
    }
    case "view_cart": {
      const qty = typeof payload?.total_quantity === "number" ? payload.total_quantity : 0;
      return qty > 0 ? `Cart has ${qty} ${qty === 1 ? "item" : "items"}.` : "Your cart is empty.";
    }
    case "preview_order": {
      const total = typeof payload?.grand_total_inr === "number" ? payload.grand_total_inr : null;
      return total !== null
        ? `Order preview ready (${formatCurrencyInr(total)}).`
        : "Order preview ready.";
    }
    case "place_order": {
      const status = typeof payload?.status === "string" ? payload.status : "PLACED";
      return `Order placed (${status}).`;
    }
    case "track_order": {
      const status = typeof payload?.status === "string" ? payload.status.replaceAll("_", " ") : "updated";
      return `Order status: ${status}.`;
    }
    case "cancel_order":
      return "Order cancelled.";
    default:
      return "Completed.";
  }
}

export function buildConfirmationMessage(options: {
  requiresHighValueAck: boolean;
  requiresBudgetOverrideAck: boolean;
  highValueChecked: boolean;
  budgetOverrideChecked: boolean;
  grandTotalInr: number;
}): string {
  const clauses: string[] = ["Yes, I confirm and want to place the order"];
  if (options.requiresHighValueAck && options.highValueChecked) {
    clauses.push(
      `I acknowledge this is a high-value order of ${formatCurrencyInr(options.grandTotalInr)} (over ₹2,000)`,
    );
  }
  if (options.requiresBudgetOverrideAck && options.budgetOverrideChecked) {
    clauses.push("I acknowledge and override my saved profile budget");
  }
  return `${clauses.join(". ")}.`;
}

export function isConfirmationExpired(expiresAt: string | undefined, nowMs = Date.now()): boolean {
  if (!expiresAt) return false;
  const parsed = Date.parse(expiresAt);
  if (Number.isNaN(parsed)) return false;
  return parsed <= nowMs;
}

export function safetyBadgeForAllergenStatus(status: string): {
  label: string;
  className: string;
} {
  if (status === "safe") {
    return {
      label: "Allergen check passed",
      className: "border-emerald-500/40 bg-emerald-950/50 text-emerald-200",
    };
  }
  if (status === "blocked") {
    return {
      label: "Allergen blocked",
      className: "border-red-500/50 bg-red-950/60 text-red-200",
    };
  }
  return {
    label: "Allergen unverifiable",
    className: "border-amber-500/50 bg-amber-950/60 text-amber-200",
  };
}
