import Link from "next/link";

export default function HomePage() {
  return (
    <main className="mx-auto flex max-w-4xl flex-col gap-8 px-6 py-14">
      <section className="space-y-3">
        <p className="text-xs font-semibold uppercase tracking-widest text-amber-400">
          India AI Open Hackathon — Phase 2 (M1)
        </p>
        <h1 className="text-4xl font-bold tracking-tight text-white">
          Twiggy Genie
        </h1>
        <p className="max-w-2xl text-base text-slate-300">
          Manage your account, dietary restrictions, allergen profile, and saved delivery
          addresses. Restaurant search, cart, MCP tools, and the Genie chat workspace
          will be added in subsequent milestones (M2–M4).
        </p>
      </section>

      <section
        aria-label="Account actions"
        className="grid gap-4 sm:grid-cols-3"
      >
        <Link
          href="/register"
          className="rounded-xl border border-slate-800 bg-slate-900/70 p-6 transition hover:border-amber-400/60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
        >
          <h2 className="text-lg font-semibold text-white">Create account</h2>
          <p className="mt-2 text-sm text-slate-300">
            Register with your diet, allergens, and default city.
          </p>
        </Link>

        <Link
          href="/login"
          className="rounded-xl border border-slate-800 bg-slate-900/70 p-6 transition hover:border-amber-400/60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
        >
          <h2 className="text-lg font-semibold text-white">Sign in</h2>
          <p className="mt-2 text-sm text-slate-300">
            Sign in securely using an HttpOnly server session cookie.
          </p>
        </Link>

        <Link
          href="/profile"
          className="rounded-xl border border-slate-800 bg-slate-900/70 p-6 transition hover:border-amber-400/60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
        >
          <h2 className="text-lg font-semibold text-white">Profile &amp; Addresses</h2>
          <p className="mt-2 text-sm text-slate-300">
            Update diet, allergens, budget, spice preference, and delivery addresses.
          </p>
        </Link>
      </section>
    </main>
  );
}
