"use client";

export default function GlobalErrorBoundary({
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return (
    <html lang="en">
      <body className="min-h-screen bg-slate-950 text-slate-100 antialiased">
        <main className="mx-auto flex min-h-screen max-w-lg flex-col items-center justify-center px-6 py-12 text-center">
          <div className="w-full rounded-2xl border border-red-500/40 bg-slate-900 p-6">
            <h1 className="text-xl font-bold text-white">Application Error</h1>
            <p className="mt-2 text-sm text-slate-300">
              An unexpected error interrupted Twiggy Genie. No unsafe actions were taken.
            </p>
            <button
              type="button"
              onClick={() => reset()}
              className="mt-5 rounded-lg bg-amber-400 px-4 py-2 text-sm font-semibold text-slate-950 hover:bg-amber-300"
            >
              Reload application
            </button>
          </div>
        </main>
      </body>
    </html>
  );
}
