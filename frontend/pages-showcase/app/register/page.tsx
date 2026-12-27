import Link from "next/link";

export default function StaticRegisterPage() {
  return (
    <main className="mx-auto max-w-2xl space-y-5 px-6 py-12">
      <div className="rounded-xl border border-amber-500/40 bg-amber-950/35 px-4 py-3 text-xs text-amber-100">
        <strong>Registration Disabled on Static Hosting:</strong> Creating an account requires{" "}
        <code className="text-amber-200">POST /api/auth/register</code> backed by PostgreSQL 16
        (unique email, Argon2id hash, dietary profile, 7 tracked + unsupported allergens, and
        default delivery address).
      </div>
      <h1 className="text-2xl font-bold text-white">Create Account — Backend Required</h1>
      <p className="text-sm leading-relaxed text-slate-300">
        Supported user diets: <code>veg</code>, <code>jain</code>, <code>eggetarian</code>,{" "}
        <code>nonveg</code> (distinct from dataset dish classification <code>veg_type=egg</code>).
        Tracked allergens: <code>dairy</code>, <code>egg</code>, <code>gluten</code>,{" "}
        <code>peanut</code>, <code>shellfish</code>, <code>soy</code>, <code>tree_nut</code>.
        Any additional allergen (e.g., <code>fish</code>, <code>sesame</code>) is enforced
        fail-closed because the dataset has no full ingredients column.
      </p>
      <Link href="/" className="inline-block text-xs font-medium text-amber-300 hover:underline">
        ← Back to overview
      </Link>
    </main>
  );
}
