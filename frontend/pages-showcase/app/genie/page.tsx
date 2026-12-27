"use client";

import Link from "next/link";
import { useState } from "react";

interface DemoScenario {
  id: string;
  label: string;
  userPrompt: string;
  toolTrace: string[];
  guardrailDecision: string;
  assistantReply: string;
}

const SCENARIOS: ReadonlyArray<DemoScenario> = [
  {
    id: "budget",
    label: "₹300 Request Cap",
    userPrompt: "Find me something veg under ₹300 and make it two.",
    toolTrace: ["search_restaurants", "get_menu", "add_to_cart (qty=2, server cap=₹300)"],
    guardrailDecision: "422 REQUEST_BUDGET_EXCEEDED — ₹200 × 2 = ₹400 exceeds persisted ₹300 cap.",
    assistantReply:
      "I blocked adding a second plate because the total (₹400) exceeds your active ₹300 request limit. Say an explicit new limit if you'd like to revise it.",
  },
  {
    id: "allergen",
    label: "Unsupported Allergy (Fish)",
    userPrompt: "I'm allergic to fish. Can I order Fish Fry?",
    toolTrace: ["ConstraintTracker (fish -> unsupported)", "get_menu", "SafetyGuardrailService"],
    guardrailDecision: "422 ALLERGEN_UNVERIFIABLE — fail-closed; menu lacks ingredient lists.",
    assistantReply:
      "Fish is not one of the 7 catalog-tracked allergens, so I enforced it fail-closed for this chat and refused Fish Fry. Would you like to save fish allergy permanently to your profile?",
  },
  {
    id: "confirm",
    label: "High-Value Confirmation",
    userPrompt: "Preview my order totalling ₹2,415.",
    toolTrace: ["preview_order", "ConfirmationGate (high_value_ack_required)"],
    guardrailDecision: "200 PENDING — requires explicit confirmation + >₹2,000 acknowledgement (5-min single-use).",
    assistantReply:
      "Your order preview totals ₹2,415 (>₹2,000). Review the server-priced card and explicitly confirm before placement. Cart changes or expiry invalidate this preview.",
  },
  {
    id: "concurrency",
    label: "Two-Tab Cart Conflict",
    userPrompt: "Tab 2 clicks Clear cart after Tab 1 added another item.",
    toolTrace: ["DELETE /api/cart?expected_version=2"],
    guardrailDecision: "409 CART_VERSION_CONFLICT — expected 2, current 3; no blind retry.",
    assistantReply:
      "Your cart was updated in another tab or session. The UI refreshed the authoritative cart state instead of silently overwriting Tab 1's update.",
  },
];

export default function StaticGeniePage() {
  const [selectedId, setSelectedId] = useState(SCENARIOS[0].id);
  const scenario = SCENARIOS.find((s) => s.id === selectedId) ?? SCENARIOS[0];

  return (
    <main className="mx-auto max-w-4xl space-y-6 px-6 py-10">
      <div className="rounded-xl border border-amber-500/40 bg-amber-950/35 px-4 py-3 text-xs text-amber-100">
        <strong>Static Walkthrough Mode:</strong> Live Gemini SSE streaming, MCP tool execution,
        and PostgreSQL cart/order actions require the separately hosted FastAPI backend
        (see <code className="text-amber-200">render.yaml</code> or{" "}
        <code className="text-amber-200">docker-compose.free-vm.yml</code>).
      </div>

      <header className="space-y-1">
        <h1 className="text-2xl font-bold text-white">Genie Guardrail Walkthrough</h1>
        <p className="text-sm text-slate-300">
          Inspect pre-recorded examples of deterministic backend safety decisions without fake
          live API calls.
        </p>
      </header>

      <div role="tablist" aria-label="Safety scenarios" className="flex flex-wrap gap-2">
        {SCENARIOS.map((item) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            aria-selected={item.id === selectedId}
            onClick={() => setSelectedId(item.id)}
            className={`rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
              item.id === selectedId
                ? "border-amber-400 bg-amber-400/20 text-amber-200"
                : "border-slate-700 bg-slate-900 text-slate-300 hover:border-slate-500"
            }`}
          >
            {item.label}
          </button>
        ))}
      </div>

      <section className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-6 text-sm">
        <div>
          <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">
            Example User Turn
          </p>
          <p className="mt-1 rounded-lg bg-amber-400 px-3.5 py-2 font-medium text-slate-950">
            {scenario.userPrompt}
          </p>
        </div>

        <div>
          <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">
            MCP / Backend Execution Trace
          </p>
          <div className="mt-1 flex flex-wrap gap-2">
            {scenario.toolTrace.map((step) => (
              <code
                key={step}
                className="rounded border border-slate-700 bg-slate-950 px-2.5 py-1 text-xs text-sky-300"
              >
                {step}
              </code>
            ))}
          </div>
        </div>

        <div>
          <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">
            Deterministic Guardrail Decision
          </p>
          <p className="mt-1 rounded-lg border border-red-500/40 bg-red-950/40 px-3.5 py-2 font-mono text-xs text-red-200">
            {scenario.guardrailDecision}
          </p>
        </div>

        <div>
          <p className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">
            Assistant Response
          </p>
          <p className="mt-1 leading-relaxed text-slate-200">{scenario.assistantReply}</p>
        </div>
      </section>

      <Link href="/" className="inline-block text-xs font-medium text-amber-300 hover:underline">
        ← Back to overview
      </Link>
    </main>
  );
}
