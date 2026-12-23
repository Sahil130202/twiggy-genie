"use client";

import { formatCurrencyInr, safetyBadgeForAllergenStatus } from "@/lib/toolFormatters";
import { MenuDishItem, MenuRestaurantInfo, RestaurantSearchItem } from "@/lib/types";

interface RestaurantCardsProps {
  restaurants: RestaurantSearchItem[];
  onQuickPrompt?: (prompt: string) => void;
  disabled?: boolean;
}

export function RestaurantCards({
  restaurants,
  onQuickPrompt,
  disabled = false,
}: RestaurantCardsProps) {
  if (restaurants.length === 0) return null;

  return (
    <ul
      aria-label="Matching restaurants"
      className="my-3 grid gap-3 sm:grid-cols-2"
    >
      {restaurants.slice(0, 6).map((r) => (
        <li
          key={r.id}
          className="flex flex-col justify-between rounded-xl border border-slate-800 bg-slate-900/80 p-3.5"
        >
          <div>
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <h4 className="truncate text-sm font-semibold text-white">{r.name}</h4>
                <p className="text-xs text-slate-400">
                  {r.cuisine} · {r.city} · {"₹".repeat(Math.max(1, Math.min(4, r.price_band)))}
                </p>
              </div>
              <span
                className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-semibold ${
                  r.is_open
                    ? "border-emerald-500/40 bg-emerald-950/60 text-emerald-200"
                    : "border-red-500/40 bg-red-950/60 text-red-200"
                }`}
              >
                {r.is_open ? "Open" : "Closed"}
              </span>
            </div>

            <dl className="mt-2.5 flex flex-wrap gap-x-3 gap-y-1 text-xs text-slate-300">
              <div>
                <dt className="sr-only">Rating</dt>
                <dd>★ {r.rating.toFixed(1)}</dd>
              </div>
              <div>
                <dt className="sr-only">Estimated ETA</dt>
                <dd>{r.estimated_eta_minutes} min</dd>
              </div>
              <div>
                <dt className="sr-only">Safe dishes</dt>
                <dd className={r.safe_dish_count > 0 ? "text-emerald-300" : "text-amber-300"}>
                  {r.safe_dish_count}/{r.available_dish_count} safe dishes
                </dd>
              </div>
            </dl>
          </div>

          {onQuickPrompt && (
            <button
              type="button"
              disabled={disabled}
              onClick={() => onQuickPrompt(`Show me the menu for ${r.name} (${r.id}).`)}
              className="mt-3 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs font-medium text-amber-300 transition hover:border-amber-400 hover:text-amber-200 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
            >
              View menu
            </button>
          )}
        </li>
      ))}
    </ul>
  );
}

interface MenuCardsProps {
  restaurant: MenuRestaurantInfo;
  dishes: MenuDishItem[];
  onQuickPrompt?: (prompt: string) => void;
  disabled?: boolean;
}

export function MenuCards({
  restaurant,
  dishes,
  onQuickPrompt,
  disabled = false,
}: MenuCardsProps) {
  return (
    <section
      aria-label={`Menu for ${restaurant.name}`}
      className="my-3 rounded-xl border border-slate-800 bg-slate-900/70 p-3.5"
    >
      <div className="flex flex-wrap items-start justify-between gap-2 border-b border-slate-800 pb-2.5">
        <div>
          <h4 className="text-sm font-semibold text-white">{restaurant.name}</h4>
          <p className="text-xs text-slate-400">
            {restaurant.cuisine} · {restaurant.city} · ★ {restaurant.rating.toFixed(1)} ·{" "}
            {restaurant.safe_dish_count}/{restaurant.available_dish_count} safe dishes
          </p>
        </div>
        <span
          className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold ${
            restaurant.is_open
              ? "border-emerald-500/40 bg-emerald-950/60 text-emerald-200"
              : "border-red-500/40 bg-red-950/60 text-red-200"
          }`}
        >
          {restaurant.is_open ? "Open" : "Closed"}
        </span>
      </div>

      {!restaurant.is_open && (
        <p
          role="note"
          className="mt-2.5 rounded-lg border border-red-500/40 bg-red-950/40 px-3 py-2 text-xs text-red-200"
        >
          {restaurant.closed_notice || "This restaurant is currently closed for ordering."}
        </p>
      )}

      <ul className="mt-2.5 divide-y divide-slate-800/80">
        {dishes.slice(0, 8).map((dish) => {
          const allergenBadge = safetyBadgeForAllergenStatus(dish.allergen_status);
          return (
            <li
              key={dish.id}
              className="flex flex-wrap items-center justify-between gap-3 py-2.5 text-xs"
            >
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-medium text-white">{dish.name}</span>
                  <span className="rounded border border-slate-700 px-1.5 py-0.5 text-[10px] uppercase text-slate-300">
                    {dish.veg_type}
                  </span>
                  {dish.jain_friendly === true && (
                    <span className="rounded border border-emerald-500/40 px-1.5 py-0.5 text-[10px] text-emerald-300">
                      Jain
                    </span>
                  )}
                  <span className="text-[11px] text-slate-400">
                    Spice {dish.spice_level}/5 · {dish.eta_minutes}m
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <span className={`rounded-full border px-2 py-0.5 text-[10px] ${allergenBadge.className}`}>
                    {allergenBadge.label}
                  </span>
                  {!dish.diet_compatible && (
                    <span className="rounded-full border border-red-500/40 bg-red-950/50 px-2 py-0.5 text-[10px] text-red-200">
                      Diet incompatible
                    </span>
                  )}
                  {!dish.is_available && (
                    <span className="rounded-full border border-slate-600 bg-slate-800 px-2 py-0.5 text-[10px] text-slate-300">
                      Unavailable
                    </span>
                  )}
                </div>
              </div>

              <div className="flex items-center gap-2.5">
                <span className="font-semibold text-white">{formatCurrencyInr(dish.price)}</span>
                {onQuickPrompt && dish.is_orderable && (
                  <button
                    type="button"
                    disabled={disabled}
                    onClick={() => onQuickPrompt(`Add 1 ${dish.name} (${dish.id}) to my cart.`)}
                    className="rounded-lg bg-amber-400 px-2.5 py-1 text-[11px] font-semibold text-slate-950 transition hover:bg-amber-300 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
                  >
                    Add
                  </button>
                )}
              </div>
            </li>
          );
        })}
      </ul>
      {dishes.length > 8 && (
        <p className="mt-2 text-[11px] text-slate-400">
          Showing 8 of {dishes.length} dishes. Ask Genie to filter by spice, price, or diet.
        </p>
      )}
    </section>
  );
}
