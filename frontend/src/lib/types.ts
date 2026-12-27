export type Diet = "veg" | "jain" | "eggetarian" | "nonveg";

export const SUPPORTED_DIETS: ReadonlyArray<{
  value: Diet;
  label: string;
  description: string;
}> = [
  { value: "veg", label: "Vegetarian", description: "Vegetarian dishes only" },
  { value: "jain", label: "Jain", description: "Strict Jain-compatible vegetarian dishes only" },
  {
    value: "eggetarian",
    label: "Eggetarian",
    description: "Vegetarian and egg-containing dishes (no meat/seafood)",
  },
  { value: "nonveg", label: "Non-Vegetarian", description: "All dietary categories" },
];

export const SUPPORTED_ALLERGENS: ReadonlyArray<{ value: string; label: string }> = [
  { value: "dairy", label: "Dairy" },
  { value: "egg", label: "Egg" },
  { value: "gluten", label: "Gluten" },
  { value: "peanut", label: "Peanut" },
  { value: "shellfish", label: "Shellfish" },
  { value: "soy", label: "Soy" },
  { value: "tree_nut", label: "Tree Nut" },
];

export const CITY_CENTROIDS: Record<string, { lat: number; lng: number }> = {
  Bengaluru: { lat: 12.96801, lng: 77.5871 },
  Chennai: { lat: 13.06893, lng: 80.27467 },
  Delhi: { lat: 28.62248, lng: 77.21457 },
  Hyderabad: { lat: 17.38923, lng: 78.48036 },
  Mumbai: { lat: 19.05897, lng: 72.87822 },
  Pune: { lat: 18.51159, lng: 73.87447 },
};

export const SUPPORTED_CITIES = Object.keys(CITY_CENTROIDS);

export interface UserProfile {
  id: string;
  email: string;
  full_name: string;
  diet: Diet;
  allergens: string[];
  unsupported_allergens: string[];
  city: string;
  budget_inr: number | null;
  max_spice_level: number | null;
  is_eval_user: boolean;
  updated_at: string;
}

export interface DeliveryAddress {
  id: string;
  label: string;
  address_line: string;
  city: string;
  lat: number;
  lng: number;
  is_default: boolean;
  created_at: string;
}

export interface ApiErrorPayload {
  error?: {
    code?: string;
    message?: string;
    details?: {
      errors?: Array<{ loc?: Array<string | number>; msg?: string }>;
    };
  };
}

export function formatApiError(payload: ApiErrorPayload | null, fallback: string): string {
  const err = payload?.error;
  if (!err) return fallback;
  const fieldErrors = err.details?.errors;
  if (Array.isArray(fieldErrors) && fieldErrors.length > 0) {
    return fieldErrors
      .map((item) => {
        const field = item.loc ? item.loc.filter((p) => p !== "body").join(".") : "";
        return field ? `${field}: ${item.msg ?? "Invalid value"}` : (item.msg ?? "Invalid value");
      })
      .join(" | ");
  }
  return err.message ?? fallback;
}

export type AllergenStatus = "safe" | "blocked" | "unverifiable";
export type DishVegType = "veg" | "egg" | "nonveg";
export type OrderStatus =
  | "PLACED"
  | "ACCEPTED"
  | "PREPARING"
  | "OUT_FOR_DELIVERY"
  | "DELIVERED"
  | "CANCELLED";

export interface ActiveConfirmationState {
  confirmation_id: string;
  status: "PENDING" | "CONSUMED" | "EXPIRED" | "INVALIDATED";
  is_actionable: boolean;
  stale_reason: string | null;
  restaurant_id: string;
  restaurant_name: string;
  items: ConfirmationItem[];
  subtotal_inr: number;
  delivery_fee_inr: number;
  tax_inr: number;
  grand_total_inr: number;
  eta_minutes: number;
  delivery_address?: {
    id?: string;
    label?: string;
    city?: string;
  } | null;
  profile_budget_inr: number | null;
  request_max_total_inr: number | null;
  requires_high_value_ack: boolean;
  requires_budget_override_ack: boolean;
  high_value_ack_granted: boolean;
  budget_override_ack_granted: boolean;
  secondary_confirmation_required: boolean;
  missing_acknowledgments: string[];
  expires_at: string;
  server_now: string;
}

export interface PendingAllergenConsentState {
  status: "PENDING_CONSENT" | "ACCEPTED" | "DECLINED";
  pending_allergens: string[];
  conversation_id: string;
}

export interface ConversationSummary {
  id: string;
  active_max_total_inr: number | null;
  active_unsupported_allergens: string[];
  active_confirmation_id: string | null;
  confirmation_gate_status: string;
  active_confirmation?: ActiveConfirmationState | null;
  pending_allergen_consent?: PendingAllergenConsentState | null;
  created_at: string;
  updated_at: string;
}

export interface ConversationMessage {
  id: string;
  conversation_id: string;
  turn_id: string;
  role: "user" | "assistant" | "tool" | string;
  content: string;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface CartItem {
  dish_id: string;
  dish_name: string;
  quantity: number;
  unit_price_inr: number;
  line_total_inr: number;
  veg_type: DishVegType;
  jain_friendly: boolean | null;
  allergens: string[] | null;
  is_available: boolean;
  restaurant_is_open: boolean;
  diet_compatible: boolean;
  allergen_status: AllergenStatus;
  matched_allergens: string[];
  unsupported_allergens: string[];
  safe_for_user: boolean;
  reason_code: string | null;
}

export interface CartState {
  cart_id: string | null;
  version: number;
  restaurant_id: string | null;
  restaurant_name: string | null;
  restaurant_is_open: boolean | null;
  items: CartItem[];
  item_count: number;
  total_quantity: number;
  subtotal_inr: number;
  delivery_fee_inr: number;
  tax_inr: number;
  grand_total_inr: number;
  all_items_safe: boolean;
  all_items_available: boolean;
  profile_budget_inr: number | null;
  exceeds_profile_budget: boolean;
  high_value_threshold_inr: number;
  requires_high_value_ack: boolean;
  updated_at: string | null;
}

export interface RestaurantSearchItem {
  id: string;
  name: string;
  city: string;
  cuisine: string;
  description: string;
  rating: number;
  open_hours: string;
  is_open: boolean;
  price_band: number;
  estimated_eta_minutes: number;
  travel_minutes: number;
  available_dish_count: number;
  safe_dish_count: number;
  matching_safe_dish_count: number;
}

export interface MenuDishItem {
  id: string;
  restaurant_id: string;
  name: string;
  veg_type: DishVegType;
  jain_friendly: boolean | null;
  spice_level: number;
  allergens: string[] | null;
  price: number;
  prep_minutes: number;
  rating: number;
  is_available: boolean;
  is_orderable: boolean;
  eta_minutes: number;
  safe_for_user: boolean;
  diet_compatible: boolean;
  allergen_status: AllergenStatus;
  matched_allergens: string[];
  unsupported_allergens: string[];
  reason_code: string | null;
}

export interface MenuRestaurantInfo {
  id: string;
  name: string;
  city: string;
  cuisine: string;
  description: string;
  rating: number;
  open_hours: string;
  is_open: boolean;
  price_band: number;
  travel_minutes: number;
  available_dish_count: number;
  safe_dish_count: number;
  closed_notice?: string | null;
}

export interface ConfirmationItem {
  dish_id?: string;
  dish_name?: string;
  quantity?: number;
  unit_price_inr?: number;
  line_total_inr?: number;
}

export interface ConfirmationPreviewPayload {
  conversation_id: string;
  turn_id: string;
  secondary_confirmation_required?: boolean;
  missing_acknowledgments?: string[];
  reason_code?: string;
  confirmation_id: string;
  restaurant_id: string;
  restaurant_name: string;
  items: ConfirmationItem[];
  subtotal_inr: number;
  delivery_fee_inr: number;
  tax_inr: number;
  grand_total_inr: number;
  eta_minutes: number;
  delivery_address?: {
    id?: string;
    label?: string;
    address_line?: string;
    city?: string;
  } | null;
  profile_budget_inr: number | null;
  request_max_total_inr: number | null;
  requires_high_value_ack: boolean;
  requires_budget_override_ack: boolean;
  high_value_ack_granted?: boolean;
  budget_override_ack_granted?: boolean;
  expires_at: string;
}

export interface OrderItemSnapshot {
  id: string;
  dish_id: string;
  dish_name: string;
  quantity: number;
  unit_price_inr: number;
  line_total_inr: number;
  veg_type: DishVegType;
  jain_friendly: boolean | null;
  allergens: string[] | null;
}

export interface OrderStatusEvent {
  id: string;
  status: OrderStatus;
  note: string | null;
  occurred_at: string;
}

export interface OrderRecord {
  id: string;
  confirmation_id: string;
  restaurant_id: string;
  restaurant_name: string;
  status: OrderStatus;
  delivery_address_snapshot: string;
  delivery_lat: number;
  delivery_lng: number;
  subtotal_inr: number;
  delivery_fee_inr: number;
  tax_inr: number;
  grand_total_inr: number;
  eta_minutes: number;
  placed_at: string;
  cancelled_at: string | null;
  updated_at: string;
  items: OrderItemSnapshot[];
  status_events: OrderStatusEvent[];
}

export interface UsageSummaryPayload {
  conversation_id: string;
  turn_id: string;
  provider: string;
  model: string;
  llm_calls: number;
  tool_calls: number;
  input_tokens: number | null;
  output_tokens: number | null;
  usage_available: boolean;
}

export type ToolTraceStatus = "running" | "success" | "error";

export interface ToolTraceEntry {
  id: string;
  toolName: string;
  summary: string;
  status: ToolTraceStatus;
  errorCode?: string | null;
  latencyMs?: number | null;
  arguments?: Record<string, unknown>;
  payload?: Record<string, unknown>;
}
