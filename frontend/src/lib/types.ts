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
