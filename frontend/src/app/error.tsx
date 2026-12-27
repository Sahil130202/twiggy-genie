"use client";

import Link from "next/link";

export default function AppErrorBoundary({
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return (
    <main className="mx-auto flex min-h-[calc(100vh-57px)] max-w-lg flex-col items-center justify-center px-6 py-12 text-center">
      <div className="w-full rounded-2xl border border-red-500/40 bg-slate-900/80 p-6 shadow-lg">
        <p className="text-xs font-semibold uppercase tracking-wide text-red-300">
          Something went wrong
        </p>
        <h1 className="mt-2 text-xl font-bold text-white">
          Twiggy Genie encountered an unexpected error
        </h1>
        <p className="mt-2 text-sm text-slate-300">
          Your saved profile, cart, and placed orders remain safe on the server. Try reloading
          this view or returning to Genie.
        </p>
        <div className="mt-6 flex flex-wrap justify-center gap-3">
          <button
            type="button"
            onClick={() => reset()}
            className="rounded-lg bg-amber-400 px-4 py-2 text-sm font-semibold text-slate-950 transition hover:bg-amber-300 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
          >
            Try again
          </button>
          <Link
            href="/genie"
            className="rounded-lg border border-slate-700 bg-slate-950 px-4 py-2 text-sm font-medium text-slate-200 transition hover:border-amber-400 hover:text-white"
          >
            Back to Genie
          </Link>
        </div>
      </div>
    </main>
  );
}
