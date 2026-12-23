"use client";

import { formatCurrencyInr } from "@/lib/toolFormatters";
import { OrderRecord, OrderStatus } from "@/lib/types";

const LIFECYCLE_STEPS: ReadonlyArray<{ status: OrderStatus; label: string }> = [
  { status: "PLACED", label: "Placed" },
  { status: "ACCEPTED", label: "Accepted" },
  { status: "PREPARING", label: "Preparing" },
  { status: "OUT_FOR_DELIVERY", label: "Out for delivery" },
  { status: "DELIVERED", label: "Delivered" },
];

const CANCELLABLE_STATUSES: ReadonlySet<OrderStatus> = new Set(["PLACED", "ACCEPTED"]);

interface OrderTrackerPanelProps {
  orders: OrderRecord[];
  selectedOrderId: string | null;
  loading?: boolean;
  cancellingId?: string | null;
  error?: string | null;
  onSelectOrder: (orderId: string) => void;
  onRefresh: () => void;
  onCancelOrder: (orderId: string) => void;
}

export function OrderTrackerPanel({
  orders,
  selectedOrderId,
  loading = false,
  cancellingId = null,
  error = null,
  onSelectOrder,
  onRefresh,
  onCancelOrder,
}: OrderTrackerPanelProps) {
  const activeOrder =
    orders.find((o) => o.id === selectedOrderId) || orders[0] || null;

  const activeStepIndex = activeOrder
    ? LIFECYCLE_STEPS.findIndex((s) => s.status === activeOrder.status)
    : -1;

  return (
    <section aria-label="Order tracking" className="space-y-3">
      <div className="flex items-center justify-between">
        <h2 className="text-sm font-semibold text-white">Orders</h2>
        <button
          type="button"
          onClick={onRefresh}
          disabled={loading}
          className="text-xs font-medium text-amber-300 hover:text-amber-200 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
        >
          {loading ? "Updating..." : "Refresh"}
        </button>
      </div>

      {error && (
        <div
          role="alert"
          className="rounded-lg border border-red-500/40 bg-red-950/50 px-3 py-2 text-xs text-red-200"
        >
          {error}
        </div>
      )}

      {!activeOrder ? (
        <div className="rounded-xl border border-dashed border-slate-800 bg-slate-900/40 p-4 text-center text-xs text-slate-400">
          No orders yet. Confirmed orders will appear here with simulated status tracking.
        </div>
      ) : (
        <div className="space-y-3 rounded-xl border border-slate-800 bg-slate-900/70 p-3.5">
          {orders.length > 1 && (
            <div>
              <label htmlFor="order-select" className="sr-only">
                Select order
              </label>
              <select
                id="order-select"
                value={activeOrder.id}
                onChange={(e) => onSelectOrder(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              >
                {orders.map((ord) => (
                  <option key={ord.id} value={ord.id}>
                    {ord.restaurant_name} · {formatCurrencyInr(ord.grand_total_inr)} ·{" "}
                    {ord.status}
                  </option>
                ))}
              </select>
            </div>
          )}

          <div className="flex items-start justify-between gap-2 border-b border-slate-800 pb-2.5">
            <div className="min-w-0">
              <p className="truncate text-sm font-semibold text-white">
                {activeOrder.restaurant_name}
              </p>
              <p className="font-mono text-[10px] text-slate-400">
                #{activeOrder.id.slice(0, 8)}
              </p>
            </div>
            <span
              className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-semibold ${
                activeOrder.status === "CANCELLED"
                  ? "border-red-500/40 bg-red-950/60 text-red-200"
                  : activeOrder.status === "DELIVERED"
                    ? "border-emerald-500/40 bg-emerald-950/60 text-emerald-200"
                    : "border-amber-500/40 bg-amber-950/50 text-amber-200"
              }`}
            >
              {activeOrder.status.replaceAll("_", " ")}
            </span>
          </div>

          {activeOrder.status === "CANCELLED" ? (
            <p className="rounded-lg border border-red-500/30 bg-red-950/40 px-2.5 py-2 text-xs text-red-200">
              This order was cancelled
              {activeOrder.cancelled_at
                ? ` at ${new Date(activeOrder.cancelled_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`
                : ""}
              .
            </p>
          ) : (
            <ol aria-label="Order progress" className="space-y-1.5">
              {LIFECYCLE_STEPS.map((step, idx) => {
                const completed = activeStepIndex >= idx;
                const current = activeStepIndex === idx;
                return (
                  <li
                    key={step.status}
                    aria-current={current ? "step" : undefined}
                    className="flex items-center gap-2 text-xs"
                  >
                    <span
                      aria-hidden="true"
                      className={`inline-block h-2.5 w-2.5 rounded-full ${
                        completed ? "bg-amber-400" : "border border-slate-600 bg-slate-950"
                      }`}
                    />
                    <span className={completed ? "font-medium text-white" : "text-slate-500"}>
                      {step.label}
                    </span>
                  </li>
                );
              })}
            </ol>
          )}

          <div className="space-y-1 border-t border-slate-800 pt-2 text-[11px] text-slate-300">
            <p className="font-medium text-slate-200">
              Total: {formatCurrencyInr(activeOrder.grand_total_inr)} · ETA ~{activeOrder.eta_minutes}m
            </p>
            <p className="truncate text-slate-400">{activeOrder.delivery_address_snapshot}</p>
            <ul className="mt-1 space-y-0.5 text-slate-400">
              {activeOrder.items.map((item) => (
                <li key={item.id}>
                  {item.quantity}× {item.dish_name}
                </li>
              ))}
            </ul>
          </div>

          {activeOrder.status_events.length > 0 && (
            <details className="text-[11px] text-slate-400">
              <summary className="cursor-pointer font-medium text-slate-300 hover:text-white">
                Status history ({activeOrder.status_events.length})
              </summary>
              <ul className="mt-1.5 space-y-1 pl-2">
                {activeOrder.status_events.map((ev) => (
                  <li key={ev.id} className="flex justify-between gap-2">
                    <span>{ev.status.replaceAll("_", " ")}</span>
                    <span>
                      {new Date(ev.occurred_at).toLocaleTimeString([], {
                        hour: "2-digit",
                        minute: "2-digit",
                        second: "2-digit",
                      })}
                    </span>
                  </li>
                ))}
              </ul>
            </details>
          )}

          {CANCELLABLE_STATUSES.has(activeOrder.status) && (
            <button
              type="button"
              disabled={cancellingId === activeOrder.id}
              onClick={() => onCancelOrder(activeOrder.id)}
              className="w-full rounded-lg border border-red-500/50 bg-red-950/40 px-3 py-1.5 text-xs font-semibold text-red-200 transition hover:bg-red-950/70 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-red-400"
            >
              {cancellingId === activeOrder.id ? "Cancelling..." : "Cancel Order"}
            </button>
          )}
        </div>
      )}
    </section>
  );
}
