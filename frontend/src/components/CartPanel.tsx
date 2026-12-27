"use client";

import { formatCurrencyInr, safetyBadgeForAllergenStatus } from "@/lib/toolFormatters";
import { CartState } from "@/lib/types";

interface CartPanelProps {
  cart: CartState | null;
  activeMaxTotalInr: number | null;
  loading?: boolean;
  mutating?: boolean;
  error?: string | null;
  conflictNotice?: string | null;
  onDismissConflict?: () => void;
  onRefresh: () => void;
  onRequestPreview?: () => void;
  onRemoveItem?: (dishId: string) => void;
  onRemoveIncompatible?: () => void;
  onClearCart?: () => void;
  previewDisabled?: boolean;
}

export function CartPanel({
  cart,
  activeMaxTotalInr,
  loading = false,
  mutating = false,
  error = null,
  conflictNotice = null,
  onDismissConflict,
  onRefresh,
  onRequestPreview,
  onRemoveItem,
  onRemoveIncompatible,
  onClearCart,
  previewDisabled = false,
}: CartPanelProps) {
  const hasIncompatibleItems = Boolean(
    cart && cart.items.length > 0 && (!cart.all_items_safe || !cart.all_items_available),
  );

  return (
    <section aria-label="Live cart" className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <h2 className="text-sm font-semibold text-white">Your Cart</h2>
        <div className="flex items-center gap-3">
          {cart && cart.items.length > 0 && onClearCart && (
            <button
              type="button"
              onClick={onClearCart}
              disabled={loading || mutating}
              className="text-xs font-medium text-red-300 hover:text-red-200 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-red-400"
            >
              Clear cart
            </button>
          )}
          <button
            type="button"
            onClick={onRefresh}
            disabled={loading || mutating}
            className="text-xs font-medium text-amber-300 hover:text-amber-200 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
          >
            {loading ? "Refreshing..." : "Refresh"}
          </button>
        </div>
      </div>

      {activeMaxTotalInr !== null && (
        <div
          role="status"
          className="rounded-lg border border-sky-500/40 bg-sky-950/40 px-3 py-2 text-xs text-sky-100"
        >
          Your current request limit: <strong>{formatCurrencyInr(activeMaxTotalInr)}</strong>
          <p className="mt-0.5 text-[11px] text-sky-200/80">
            Hard cap for this request. Say &ldquo;make my limit ₹…&rdquo; to revise it.
          </p>
        </div>
      )}

      {conflictNotice && (
        <div
          role="alert"
          data-testid="cart-conflict-banner"
          className="flex items-start justify-between gap-2 rounded-lg border border-amber-500/50 bg-amber-950/50 px-3 py-2.5 text-xs text-amber-100"
        >
          <p className="leading-relaxed">{conflictNotice}</p>
          {onDismissConflict && (
            <button
              type="button"
              onClick={onDismissConflict}
              aria-label="Dismiss cart conflict notice"
              className="shrink-0 rounded px-1.5 py-0.5 text-[11px] font-medium text-amber-200 hover:bg-amber-900/50 hover:text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
            >
              Dismiss
            </button>
          )}
        </div>
      )}

      {error && (
        <div
          role="alert"
          className="rounded-lg border border-red-500/40 bg-red-950/50 px-3 py-2 text-xs text-red-200"
        >
          {error}
        </div>
      )}

      {!cart || cart.items.length === 0 ? (
        <div className="rounded-xl border border-dashed border-slate-800 bg-slate-900/40 p-5 text-center text-xs text-slate-400">
          Your cart is empty. Ask Genie to recommend dishes or add an item from a menu.
        </div>
      ) : (
        <div className="space-y-3 rounded-xl border border-slate-800 bg-slate-900/70 p-3.5">
          <div className="flex items-start justify-between gap-2 border-b border-slate-800 pb-2.5">
            <div>
              <p className="text-sm font-semibold text-white">
                {cart.restaurant_name || cart.restaurant_id}
              </p>
              <p className="text-[11px] text-slate-400">
                {cart.total_quantity} {cart.total_quantity === 1 ? "item" : "items"}
              </p>
            </div>
            {cart.restaurant_is_open === false && (
              <span className="rounded-full border border-red-500/40 bg-red-950/60 px-2 py-0.5 text-[10px] font-semibold text-red-200">
                Restaurant closed
              </span>
            )}
          </div>

          {hasIncompatibleItems && (
            <div
              role="alert"
              className="space-y-2 rounded-lg border border-red-500/40 bg-red-950/50 px-3 py-2.5 text-xs text-red-200"
            >
              <p>
                One or more items in your cart are incompatible with your current dietary/allergen
                profile or availability.
              </p>
              {onRemoveIncompatible && (
                <button
                  type="button"
                  disabled={mutating || loading}
                  onClick={onRemoveIncompatible}
                  className="w-full rounded-md bg-red-500/80 px-2.5 py-1.5 text-[11px] font-semibold text-white transition hover:bg-red-500 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-red-300"
                >
                  {mutating ? "Updating cart..." : "Remove incompatible items"}
                </button>
              )}
            </div>
          )}

          <ul className="divide-y divide-slate-800/80">
            {cart.items.map((item) => {
              const badge = safetyBadgeForAllergenStatus(item.allergen_status);
              const itemIncompatible = !item.safe_for_user || !item.is_available;
              return (
                <li key={item.dish_id} className="space-y-1.5 py-2.5 text-xs">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="font-medium text-white">
                        {item.quantity}× {item.dish_name}
                      </p>
                      <p className="text-[11px] text-slate-400">
                        {formatCurrencyInr(item.unit_price_inr)} each · {item.veg_type}
                      </p>
                    </div>
                    <div className="flex shrink-0 flex-col items-end gap-1">
                      <span className="font-semibold text-white">
                        {formatCurrencyInr(item.line_total_inr)}
                      </span>
                      {onRemoveItem && (
                        <button
                          type="button"
                          disabled={mutating || loading}
                          onClick={() => onRemoveItem(item.dish_id)}
                          aria-label={`Remove ${item.dish_name} from cart`}
                          className={`text-[11px] font-medium transition disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400 ${
                            itemIncompatible
                              ? "text-red-300 underline hover:text-red-200"
                              : "text-slate-400 hover:text-red-300"
                          }`}
                        >
                          Remove
                        </button>
                      )}
                    </div>
                  </div>

                  <div className="flex flex-wrap gap-1.5">
                    <span className={`rounded-full border px-2 py-0.5 text-[10px] ${badge.className}`}>
                      {badge.label}
                    </span>
                    {!item.diet_compatible && (
                      <span className="rounded-full border border-red-500/40 bg-red-950/60 px-2 py-0.5 text-[10px] text-red-200">
                        Diet blocked
                      </span>
                    )}
                    {!item.is_available && (
                      <span className="rounded-full border border-slate-600 bg-slate-800 px-2 py-0.5 text-[10px] text-slate-300">
                        Unavailable
                      </span>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>

          {/* Authoritative server-side pricing verbatim (no client recalculation) */}
          <dl className="space-y-1 border-t border-slate-800 pt-2.5 text-xs">
            <div className="flex justify-between text-slate-300">
              <dt>Subtotal</dt>
              <dd>{formatCurrencyInr(cart.subtotal_inr)}</dd>
            </div>
            <div className="flex justify-between text-slate-300">
              <dt>Delivery fee</dt>
              <dd>{formatCurrencyInr(cart.delivery_fee_inr)}</dd>
            </div>
            <div className="flex justify-between text-slate-300">
              <dt>Tax</dt>
              <dd>{formatCurrencyInr(cart.tax_inr)}</dd>
            </div>
            <div className="flex justify-between pt-1 text-sm font-semibold text-white">
              <dt>Grand total</dt>
              <dd>{formatCurrencyInr(cart.grand_total_inr)}</dd>
            </div>
          </dl>

          {cart.profile_budget_inr !== null && (
            <p
              className={`rounded-lg border px-2.5 py-1.5 text-[11px] ${
                cart.exceeds_profile_budget
                  ? "border-amber-500/40 bg-amber-950/40 text-amber-200"
                  : "border-slate-800 bg-slate-950/60 text-slate-400"
              }`}
            >
              Usual profile budget: {formatCurrencyInr(cart.profile_budget_inr)}
              {cart.exceeds_profile_budget ? " (exceeded — acknowledgment required at preview)" : ""}
            </p>
          )}

          {cart.requires_high_value_ack && (
            <p className="rounded-lg border border-amber-500/40 bg-amber-950/40 px-2.5 py-1.5 text-[11px] text-amber-200">
              High-value order (&gt; {formatCurrencyInr(cart.high_value_threshold_inr)}): extra
              confirmation required before placing.
            </p>
          )}

          {onRequestPreview && (
            <button
              type="button"
              disabled={previewDisabled || mutating || !cart.all_items_safe || !cart.all_items_available}
              onClick={onRequestPreview}
              className="w-full rounded-lg bg-amber-400 px-3 py-2 text-xs font-semibold text-slate-950 transition hover:bg-amber-300 disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
            >
              Preview Order with Genie
            </button>
          )}
        </div>
      )}
    </section>
  );
}
