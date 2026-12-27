import Link from "next/link";

const MCP_TOOLS = [
  "search_restaurants",
  "get_menu",
  "add_to_cart",
  "view_cart",
  "preview_order",
  "place_order",
  "track_order",
  "cancel_order",
];

const FUNCTIONAL_FEATURES = [
  "Static landing page, architecture overview & dataset metrics (120 restaurants, 3,000 dishes)",
  "Client-side navigation across /, /genie/, /login/, /register/, and /profile/ with /twiggy-genie/ base path",
  "Interactive deterministic safety walkthrough (allergens, Jain NULL, request budget, confirmation flow)",
  "Zero secrets bundled in browser assets; full security controls remain intact in source",
];

const BACKEND_REQUIRED_FEATURES = [
  "Next.js BFF API routes (20 handlers under /api/*) and HttpOnly/Secure session cookies",
  "Argon2id registration/login, HS256 JWT signing, and server-side revocation (revoked_tokens)",
  "PostgreSQL 16 (catalog, carts, expected_version concurrency, order snapshots, Alembic 0005)",
  "Redis 7 atomic Lua rate limiting (noeviction + fail_closed) and /readyz write probe",
  "Official MCP Python SDK Streamable HTTP endpoint (/mcp) and all 8 live tools",
  "Live Gemini 3.5 Flash-Lite chat orchestration & SSE token/tool streaming (/api/chat/stream)",
];

export default function StaticHomePage() {
  return (
    <main className="mx-auto flex max-w-4xl flex-col gap-10 px-6 py-12">
      <div
        role="status"
        className="rounded-xl border border-amber-500/40 bg-amber-950/35 px-4 py-3 text-xs leading-relaxed text-amber-100"
      >
        <strong className="font-semibold text-amber-200">Static Preview Notice:</strong>{" "}
        GitHub Pages serves static HTML/CSS/JS only and cannot execute Next.js API routes,
        HttpOnly auth cookies, SSE streaming, MCP tools, PostgreSQL 16, Redis 7, or Gemini API
        calls. Zero credentials are exposed in this bundle.
      </div>

      <section className="space-y-4">
        <p className="text-xs font-semibold uppercase tracking-widest text-amber-400">
          India AI Open Hackathon · Static Showcase
        </p>
        <h1 className="text-4xl font-bold tracking-tight text-white">Twiggy Genie</h1>
        <p className="max-w-2xl text-base leading-relaxed text-slate-300">
          Conversational AI food ordering with backend-enforced dietary, allergen, Jain,
          budget-cap, single-use confirmation, cart optimistic concurrency, and prompt-injection
          guardrails — built over 120 restaurants, 3,000 dishes, and an authenticated remote MCP
          server.
        </p>
        <div className="flex flex-wrap gap-3 pt-1 text-xs">
          <span className="rounded-full border border-slate-700 bg-slate-900 px-3 py-1 text-slate-200">
            120 Restaurants
          </span>
          <span className="rounded-full border border-slate-700 bg-slate-900 px-3 py-1 text-slate-200">
            3,000 Dishes
          </span>
          <span className="rounded-full border border-slate-700 bg-slate-900 px-3 py-1 text-slate-200">
            8 MCP Tools
          </span>
          <span className="rounded-full border border-emerald-500/40 bg-emerald-950/40 px-3 py-1 text-emerald-200">
            349 Backend Tests · 35 Frontend Tests · 15/15 Guardrails
          </span>
        </div>
      </section>

      <section aria-label="Showcase routes" className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Link
          href="/genie"
          className="rounded-xl border border-amber-500/50 bg-amber-950/20 p-5 transition hover:border-amber-400"
        >
          <h2 className="text-base font-semibold text-amber-200">Genie Preview</h2>
          <p className="mt-1.5 text-xs text-slate-300">
            Walk through sample safety, budget, and confirmation flows statically.
          </p>
        </Link>
        <Link
          href="/register"
          className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 transition hover:border-amber-400/60"
        >
          <h2 className="text-base font-semibold text-white">Registration Flow</h2>
          <p className="mt-1.5 text-xs text-slate-300">
            Diet, canonical/unsupported allergens, and backend requirements.
          </p>
        </Link>
        <Link
          href="/login"
          className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 transition hover:border-amber-400/60"
        >
          <h2 className="text-base font-semibold text-white">Session Auth Flow</h2>
          <p className="mt-1.5 text-xs text-slate-300">
            HttpOnly cookie BFF, HS256 JWT, and server-side revocation.
          </p>
        </Link>
        <Link
          href="/profile"
          className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 transition hover:border-amber-400/60"
        >
          <h2 className="text-base font-semibold text-white">Profile &amp; Safety</h2>
          <p className="mt-1.5 text-xs text-slate-300">
            Allergen enforcement, drift recovery, and address management.
          </p>
        </Link>
      </section>

      <section className="space-y-3 rounded-xl border border-slate-800 bg-slate-900/60 p-6">
        <h2 className="text-lg font-semibold text-white">Required Remote MCP Tools (/mcp)</h2>
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {MCP_TOOLS.map((tool) => (
            <code
              key={tool}
              className="rounded-lg border border-slate-800 bg-slate-950 px-3 py-2 text-center text-xs text-amber-300"
            >
              {tool}
            </code>
          ))}
        </div>
      </section>

      <section className="grid gap-4 md:grid-cols-2">
        <div className="rounded-xl border border-emerald-500/30 bg-emerald-950/15 p-5">
          <h2 className="text-sm font-semibold text-emerald-200">
            Functional on GitHub Pages
          </h2>
          <ul className="mt-3 list-disc space-y-1.5 pl-4 text-xs leading-relaxed text-slate-300">
            {FUNCTIONAL_FEATURES.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
        <div className="rounded-xl border border-red-500/30 bg-red-950/15 p-5">
          <h2 className="text-sm font-semibold text-red-200">
            Requires Separately Hosted Backend
          </h2>
          <ul className="mt-3 list-disc space-y-1.5 pl-4 text-xs leading-relaxed text-slate-300">
            {BACKEND_REQUIRED_FEATURES.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      </section>
    </main>
  );
}
