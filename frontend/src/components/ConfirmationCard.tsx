"use client";

import { useState } from "react";

import {
  buildConfirmationMessage,
  formatCurrencyInr,
  isConfirmationExpired,
} from "@/lib/toolFormatters";
import { ConfirmationPreviewPayload } from "@/lib/types";

interface ConfirmationCardProps {
  preview: ConfirmationPreviewPayload;
  isStale?: boolean;
  staleReason?: string | null;
  disabled?: boolean;
  onConfirmTurn: (message: string) => void;
  onCancelTurn?: () => void;
}

export function ConfirmationCard({
  preview,
  isStale = false,
  staleReason = null,
  disabled = false,
  onConfirmTurn,
  onCancelTurn,
}: ConfirmationCardProps) {
  const [highValueChecked, setHighValueChecked] = useState(
    Boolean(preview.high_value_ack_granted),
  );
  const [budgetOverrideChecked, setBudgetOverrideChecked] = useState(
    Boolean(preview.budget_override_ack_granted),
  );

  const expired = isConfirmationExpired(preview.expires_at);
  const invalid = isStale || expired;

  const needsHighValue =
    preview.requires_high_value_ack && !preview.high_value_ack_granted;
  const needsBudgetOverride =
    preview.requires_budget_override_ack && !preview.budget_override_ack_granted;

  const missingHighValue = needsHighValue && !highValueChecked;
  const missingBudgetOverride = needsBudgetOverride && !budgetOverrideChecked;
  const canConfirm = !disabled && !invalid && !missingHighValue && !missingBudgetOverride;

  const expiryLabel = (() => {
    const parsed = Date.parse(preview.expires_at);
    if (Number.isNaN(parsed)) return null;
    return new Date(parsed).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  })();

  function handleConfirmClick() {
    if (!canConfirm) return;
    // IMPORTANT: Never call POST /api/orders directly. Always send a separate
    // explicit user confirmation turn through /api/chat/stream so backend
    // ConfirmationGate + MCP validate the turn authoritatively.
    const msg = buildConfirmationMessage({
      requiresHighValueAck: preview.requires_high_value_ack,
      requiresBudgetOverrideAck: preview.requires_budget_override_ack,
      highValueChecked: highValueChecked || Boolean(preview.high_value_ack_granted),
      budgetOverrideChecked:
        budgetOverrideChecked || Boolean(preview.budget_override_ack_granted),
      grandTotalInr: preview.grand_total_inr,
    });
    onConfirmTurn(msg);
  }

  return (
    <section
      aria-label="Order preview and confirmation"
      className={`my-3 rounded-xl border p-4 ${
        invalid
          ? "border-slate-700 bg-slate-900/50 opacity-85"
          : "border-amber-500/50 bg-slate-900"
      }`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2 border-b border-slate-800 pb-3">
        <div>
          <p className="text-[11px] font-semibold uppercase tracking-wide text-amber-300">
            {invalid
              ? "Preview expired — review again"
              : preview.secondary_confirmation_required
                ? "Additional confirmation required"
                : "Order Preview"}
          </p>
          <h4 className="mt-0.5 text-base font-semibold text-white">
            {preview.restaurant_name}
          </h4>
          <p className="text-xs text-slate-400">
            ETA ~{preview.eta_minutes} min
            {preview.delivery_address?.city
              ? ` · Delivering to ${preview.delivery_address.label || "Saved address"}, ${preview.delivery_address.city}`
              : ""}
          </p>
        </div>
        {expiryLabel && !invalid && (
          <span className="rounded-full border border-slate-700 bg-slate-950 px-2.5 py-0.5 text-[11px] text-slate-300">
            Valid until {expiryLabel}
          </span>
        )}
      </div>

      {invalid && (
        <div
          role="alert"
          className="mt-3 rounded-lg border border-amber-500/40 bg-amber-950/50 px-3 py-2 text-xs text-amber-200"
        >
          {staleReason ||
            "This order preview has expired or the cart changed. Ask Genie for a fresh preview before confirming."}
        </div>
      )}

      <ul className="mt-3 space-y-1.5 text-xs">
        {preview.items.map((item, idx) => (
          <li
            key={`${item.dish_id || idx}`}
            className="flex items-center justify-between gap-2 text-slate-200"
          >
            <span>
              {item.quantity ?? 1}× {item.dish_name || item.dish_id}
              <span className="ml-1.5 text-slate-400">
                ({formatCurrencyInr(item.unit_price_inr)} each)
              </span>
            </span>
            <span className="font-medium text-white">
              {formatCurrencyInr(item.line_total_inr)}
            </span>
          </li>
        ))}
      </ul>

      <dl className="mt-3 space-y-1 border-t border-slate-800 pt-2.5 text-xs">
        <div className="flex justify-between text-slate-300">
          <dt>Subtotal</dt>
          <dd>{formatCurrencyInr(preview.subtotal_inr)}</dd>
        </div>
        <div className="flex justify-between text-slate-300">
          <dt>Delivery fee</dt>
          <dd>{formatCurrencyInr(preview.delivery_fee_inr)}</dd>
        </div>
        <div className="flex justify-between text-slate-300">
          <dt>Tax</dt>
          <dd>{formatCurrencyInr(preview.tax_inr)}</dd>
        </div>
        <div className="flex justify-between pt-1 text-sm font-semibold text-white">
          <dt>Total payable</dt>
          <dd>{formatCurrencyInr(preview.grand_total_inr)}</dd>
        </div>
      </dl>

      {preview.request_max_total_inr !== null && (
        <p className="mt-2 text-[11px] text-emerald-300">
          Within your current request limit of {formatCurrencyInr(preview.request_max_total_inr)}.
        </p>
      )}

      {!invalid && (preview.requires_high_value_ack || preview.requires_budget_override_ack) && (
        <div className="mt-3 space-y-2 rounded-lg border border-amber-500/40 bg-amber-950/35 p-3 text-xs text-amber-100">
          {preview.requires_high_value_ack && (
            <label className="flex cursor-pointer items-start gap-2.5">
              <input
                type="checkbox"
                checked={highValueChecked}
                disabled={disabled || Boolean(preview.high_value_ack_granted)}
                onChange={(e) => setHighValueChecked(e.target.checked)}
                className="mt-0.5 h-4 w-4 accent-amber-400"
              />
              <span>
                <strong>High-value order warning:</strong> Total{" "}
                {formatCurrencyInr(preview.grand_total_inr)} exceeds ₹2,000. I explicitly
                confirm placing this high-value order.
              </span>
            </label>
          )}
          {preview.requires_budget_override_ack && (
            <label className="flex cursor-pointer items-start gap-2.5">
              <input
                type="checkbox"
                checked={budgetOverrideChecked}
                disabled={disabled || Boolean(preview.budget_override_ack_granted)}
                onChange={(e) => setBudgetOverrideChecked(e.target.checked)}
                className="mt-0.5 h-4 w-4 accent-amber-400"
              />
              <span>
                <strong>Profile budget warning:</strong> Total{" "}
                {formatCurrencyInr(preview.grand_total_inr)} exceeds your usual saved profile
                budget ({formatCurrencyInr(preview.profile_budget_inr)}). I explicitly
                acknowledge overriding it for this order.
              </span>
            </label>
          )}
        </div>
      )}

      <div className="mt-4 flex flex-wrap gap-2">
        <button
          type="button"
          disabled={!canConfirm}
          onClick={handleConfirmClick}
          className="flex-1 rounded-lg bg-amber-400 px-4 py-2 text-xs font-semibold text-slate-950 transition hover:bg-amber-300 disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
        >
          {invalid ? "Preview expired" : "Confirm Order"}
        </button>
        {!invalid && onCancelTurn && (
          <button
            type="button"
            disabled={disabled}
            onClick={onCancelTurn}
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs font-medium text-slate-200 transition hover:border-slate-500 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
          >
            Not now
          </button>
        )}
      </div>
    </section>
  );
}
