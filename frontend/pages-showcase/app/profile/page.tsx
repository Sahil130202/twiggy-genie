import Link from "next/link";

export default function StaticProfilePage() {
  return (
    <main className="mx-auto max-w-2xl space-y-5 px-6 py-12">
      <div className="rounded-xl border border-amber-500/40 bg-amber-950/35 px-4 py-3 text-xs text-amber-100">
        <strong>Profile Management Disabled on Static Hosting:</strong> Reading and updating
        dietary preferences, unsupported allergens, budgets, and delivery addresses requires
        authenticated BFF routes <code className="text-amber-200">/api/profile</code> and{" "}
        <code className="text-amber-200">/api/profile/addresses</code> backed by PostgreSQL 16.
      </div>
      <h1 className="text-2xl font-bold text-white">Profile &amp; Safety — Backend Required</h1>
      <p className="text-sm leading-relaxed text-slate-300">
        In the full application, saving a profile change locks the user row, invalidates pending
        order confirmations, and surfaces a cart-drift recovery banner whenever existing cart
        items become incompatible with the updated diet or allergen profile.
      </p>
      <Link href="/" className="inline-block text-xs font-medium text-amber-300 hover:underline">
        ← Back to overview
      </Link>
    </main>
  );
}
