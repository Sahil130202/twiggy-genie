import Link from "next/link";

export default function HomePage() {
  return (
    <main className="mx-auto flex max-w-4xl flex-col gap-8 px-6 py-14">
      <section className="space-y-3">
        <p className="text-xs font-semibold uppercase tracking-widest text-amber-400">
          India AI Open Hackathon
        </p>
        <h1 className="text-4xl font-bold tracking-tight text-white">
          Twiggy Genie
        </h1>
        <p className="max-w-2xl text-base text-slate-300">
          Discover restaurants, browse menus, build your cart, review orders, and track
          deliveries through natural conversation — backed by deterministic safety,
          allergen, dietary, and budget guardrails.
        </p>
      </section>

      <section
        aria-label="Workspace actions"
        className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4"
      >
        <Link
          href="/genie"
          className="rounded-xl border border-amber-500/50 bg-amber-950/20 p-6 transition hover:border-amber-400 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
        >
          <h2 className="text-lg font-semibold text-amber-200">Open Genie Chat</h2>
          <p className="mt-2 text-sm text-slate-300">
            Chat with Genie, inspect live cart totals, confirm orders, and track deliveries.
          </p>
        </Link>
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
