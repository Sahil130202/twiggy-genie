import type {
  ActiveConfirmationState,
  ConfirmationItem,
  ConfirmationPreviewPayload,
  ConversationMessage,
  MenuDishItem,
  MenuRestaurantInfo,
  OrderRecord,
  RestaurantSearchItem,
  ToolTraceEntry,
  UsageSummaryPayload,
} from "./types";

export type DescribeToolFn = (
  toolName: string,
  isError: boolean,
  errorCode: string | null,
  payload?: Record<string, unknown>,
) => string;

function defaultDescribeTool(
  toolName: string,
  isError: boolean,
  errorCode: string | null,
): string {
  return isError ? `${toolName}: ${errorCode ?? "error"}` : `${toolName}: ok`;
}

export interface DisplayTurn {
  id: string;
  role: "user" | "assistant";
  content: string;
  streaming?: boolean;
  error?: string | null;
  tools?: ToolTraceEntry[];
  restaurants?: RestaurantSearchItem[];
  menu?: { restaurant: MenuRestaurantInfo; dishes: MenuDishItem[] } | null;
  confirmation?: ConfirmationPreviewPayload | null;
  confirmationStale?: boolean;
  confirmationStaleReason?: string | null;
  placedOrder?: OrderRecord | null;
  usageSummary?: UsageSummaryPayload | null;
}

export interface HydrationContext {
  activeConfirmation?: ActiveConfirmationState | null;
  orders?: OrderRecord[];
  describeTool?: DescribeToolFn;
}

function buildPreviewFromToolPayload(
  conversationId: string,
  turnId: string,
  payload: Record<string, unknown>,
): ConfirmationPreviewPayload | null {
  const confirmationId =
    typeof payload.confirmation_id === "string" ? payload.confirmation_id : "";
  const restaurantId =
    typeof payload.restaurant_id === "string" ? payload.restaurant_id : "";
  if (!confirmationId || !restaurantId) return null;

  const rawAddr =
    payload.delivery_address && typeof payload.delivery_address === "object"
      ? (payload.delivery_address as Record<string, unknown>)
      : null;

  return {
    conversation_id: conversationId,
    turn_id: turnId,
    confirmation_id: confirmationId,
    restaurant_id: restaurantId,
    restaurant_name:
      typeof payload.restaurant_name === "string"
        ? payload.restaurant_name
        : restaurantId,
    items: Array.isArray(payload.items) ? (payload.items as ConfirmationItem[]) : [],
    subtotal_inr: typeof payload.subtotal_inr === "number" ? payload.subtotal_inr : 0,
    delivery_fee_inr:
      typeof payload.delivery_fee_inr === "number" ? payload.delivery_fee_inr : 0,
    tax_inr: typeof payload.tax_inr === "number" ? payload.tax_inr : 0,
    grand_total_inr:
      typeof payload.grand_total_inr === "number" ? payload.grand_total_inr : 0,
    eta_minutes: typeof payload.eta_minutes === "number" ? payload.eta_minutes : 0,
    delivery_address: rawAddr
      ? {
          id: typeof rawAddr.id === "string" ? rawAddr.id : undefined,
          label: typeof rawAddr.label === "string" ? rawAddr.label : undefined,
          city: typeof rawAddr.city === "string" ? rawAddr.city : undefined,
        }
      : null,
    profile_budget_inr:
      typeof payload.profile_budget_inr === "number"
        ? payload.profile_budget_inr
        : null,
    request_max_total_inr:
      typeof payload.request_max_total_inr === "number"
        ? payload.request_max_total_inr
        : null,
    requires_high_value_ack: Boolean(payload.requires_high_value_ack),
    requires_budget_override_ack: Boolean(payload.requires_budget_override_ack),
    high_value_ack_granted: false,
    budget_override_ack_granted: false,
    secondary_confirmation_required: false,
    expires_at: typeof payload.expires_at === "string" ? payload.expires_at : "",
  };
}

/**
 * Reconstruct display turns from persisted conversation messages + backend-authoritative
 * confirmation state (F-15).
 *
 * Security & accuracy guarantees:
 * - NEVER restores a preview as actionable based solely on old tool history.
 * - A restored `ConfirmationCard` is actionable ONLY when it matches
 *   `activeConfirmation.confirmation_id` AND `activeConfirmation.is_actionable === true`
 *   AND `activeConfirmation.status === "PENDING"` (computed using PostgreSQL DB time).
 * - Preserves backend-verified partial acknowledgement flags (`high_value_ack_granted`,
 *   `budget_override_ack_granted`, `secondary_confirmation_required`).
 * - Restores `placedOrder` receipts from successful `place_order` tool messages, syncing
 *   latest order status from live `orders` when available.
 */
export function hydrateTurnsFromMessages(
  messages: ConversationMessage[],
  context: HydrationContext = {},
): DisplayTurn[] {
  const activeConfirmation = context.activeConfirmation ?? null;
  const ordersById = new Map<string, OrderRecord>(
    (context.orders ?? []).map((order) => [order.id, order]),
  );

  const turns: DisplayTurn[] = [];
  const toolBufferByTurn = new Map<string, ToolTraceEntry[]>();
  const catalogByTurn = new Map<
    string,
    {
      restaurants?: RestaurantSearchItem[];
      menu?: { restaurant: MenuRestaurantInfo; dishes: MenuDishItem[] } | null;
      confirmation?: ConfirmationPreviewPayload | null;
      placedOrder?: OrderRecord | null;
    }
  >();

  for (const msg of messages) {
    if (msg.role === "tool") {
      const meta = msg.metadata || {};
      const toolName = typeof meta.tool_name === "string" ? meta.tool_name : "tool";
      const isError = Boolean(meta.is_error);
      const errorCode = typeof meta.error_code === "string" ? meta.error_code : null;
      const latencyMs = typeof meta.latency_ms === "number" ? meta.latency_ms : null;

      let parsedPayload: Record<string, unknown> | undefined;
      try {
        const parsed = JSON.parse(msg.content);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          parsedPayload = parsed as Record<string, unknown>;
        }
      } catch {
        parsedPayload = undefined;
      }

      const list = toolBufferByTurn.get(msg.turn_id) ?? [];
      const describe = context.describeTool ?? defaultDescribeTool;
      list.push({
        id: msg.id,
        toolName,
        summary: describe(toolName, isError, errorCode, parsedPayload),
        status: isError ? "error" : "success",
        errorCode,
        latencyMs,
        arguments:
          meta.arguments && typeof meta.arguments === "object"
            ? (meta.arguments as Record<string, unknown>)
            : undefined,
        payload: parsedPayload,
      });
      toolBufferByTurn.set(msg.turn_id, list);

      if (!isError && parsedPayload) {
        const existingCat = catalogByTurn.get(msg.turn_id) ?? {};
        if (toolName === "search_restaurants" && Array.isArray(parsedPayload.restaurants)) {
          existingCat.restaurants = parsedPayload.restaurants as RestaurantSearchItem[];
        }
        if (
          toolName === "get_menu" &&
          parsedPayload.restaurant &&
          Array.isArray(parsedPayload.dishes)
        ) {
          existingCat.menu = {
            restaurant: parsedPayload.restaurant as MenuRestaurantInfo,
            dishes: parsedPayload.dishes as MenuDishItem[],
          };
        }
        if (toolName === "preview_order") {
          const preview = buildPreviewFromToolPayload(
            msg.conversation_id,
            msg.turn_id,
            parsedPayload,
          );
          if (preview) {
            existingCat.confirmation = preview;
          }
        }
        if (
          toolName === "place_order" &&
          typeof parsedPayload.id === "string" &&
          typeof parsedPayload.restaurant_id === "string"
        ) {
          const liveOrder = ordersById.get(parsedPayload.id);
          existingCat.placedOrder = liveOrder ?? (parsedPayload as unknown as OrderRecord);
        }
        catalogByTurn.set(msg.turn_id, existingCat);
      }
      continue;
    }

    if (msg.role === "user") {
      turns.push({ id: msg.id, role: "user", content: msg.content });
    } else if (msg.role === "assistant") {
      const cat = catalogByTurn.get(msg.turn_id);
      let confirmation: ConfirmationPreviewPayload | null = cat?.confirmation ?? null;
      let confirmationStale = false;
      let confirmationStaleReason: string | null = null;

      if (confirmation) {
        if (
          activeConfirmation &&
          activeConfirmation.confirmation_id === confirmation.confirmation_id
        ) {
          confirmation = {
            ...confirmation,
            items:
              activeConfirmation.items.length > 0
                ? activeConfirmation.items
                : confirmation.items,
            subtotal_inr: activeConfirmation.subtotal_inr,
            delivery_fee_inr: activeConfirmation.delivery_fee_inr,
            tax_inr: activeConfirmation.tax_inr,
            grand_total_inr: activeConfirmation.grand_total_inr,
            eta_minutes: activeConfirmation.eta_minutes,
            profile_budget_inr: activeConfirmation.profile_budget_inr,
            request_max_total_inr: activeConfirmation.request_max_total_inr,
            requires_high_value_ack: activeConfirmation.requires_high_value_ack,
            requires_budget_override_ack: activeConfirmation.requires_budget_override_ack,
            high_value_ack_granted: activeConfirmation.high_value_ack_granted,
            budget_override_ack_granted: activeConfirmation.budget_override_ack_granted,
            secondary_confirmation_required:
              activeConfirmation.secondary_confirmation_required,
            missing_acknowledgments: activeConfirmation.missing_acknowledgments,
            expires_at: activeConfirmation.expires_at,
          };
          if (
            activeConfirmation.is_actionable &&
            activeConfirmation.status === "PENDING"
          ) {
            confirmationStale = false;
            confirmationStaleReason = null;
          } else {
            confirmationStale = true;
            confirmationStaleReason =
              activeConfirmation.stale_reason ||
              "This order preview is no longer active. Please request a fresh preview.";
          }
        } else {
          // Never render a historical preview as actionable without matching backend PENDING state.
          confirmationStale = true;
          confirmationStaleReason =
            "This order preview is no longer active. Please request a fresh preview.";
        }
      }

      turns.push({
        id: msg.id,
        role: "assistant",
        content: msg.content,
        tools: toolBufferByTurn.get(msg.turn_id) ?? [],
        restaurants: cat?.restaurants,
        menu: cat?.menu ?? null,
        confirmation,
        confirmationStale,
        confirmationStaleReason,
        placedOrder: cat?.placedOrder ?? null,
      });
    }
  }

  return turns;
}
