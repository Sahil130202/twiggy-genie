export default function HomePage() {
  const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

  return (
    <main className="mx-auto flex min-h-screen max-w-3xl flex-col justify-center px-6 py-16">
      <header className="mb-8 space-y-2">
        <p className="text-xs font-semibold uppercase tracking-widest text-amber-400">
          India AI Open Hackathon
        </p>
        <h1 className="text-4xl font-bold tracking-tight text-white">
          Twiggy Genie
        </h1>
        <p className="text-base text-slate-300">
          Phase 1 foundational infrastructure placeholder. The Genie conversational
          ordering workspace will be implemented in Phase 5 (M4).
        </p>
      </header>

      <section
        aria-label="Bootstrap status"
        className="rounded-xl border border-slate-800 bg-slate-900/70 p-6 shadow-sm"
      >
        <h2 className="mb-4 text-sm font-semibold uppercase tracking-wider text-slate-400">
          Environment Configuration
        </h2>
        <dl className="grid gap-4 sm:grid-cols-2">
          <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-4">
            <dt className="text-xs font-medium text-slate-400">Active Milestone</dt>
            <dd className="mt-1 text-sm font-semibold text-emerald-400">
              Phase 1 — Infrastructure &amp; Schema Bootstrap
            </dd>
          </div>
          <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-4">
            <dt className="text-xs font-medium text-slate-400">Backend API URL</dt>
            <dd className="mt-1 break-all font-mono text-sm text-slate-200">
              {apiUrl}
            </dd>
          </div>
        </dl>
      </section>
    </main>
  );
}
