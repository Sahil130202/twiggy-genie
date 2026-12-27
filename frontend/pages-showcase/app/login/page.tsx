import Link from "next/link";

export default function StaticLoginPage() {
  return (
    <main className="mx-auto max-w-2xl space-y-5 px-6 py-12">
      <div className="rounded-xl border border-amber-500/40 bg-amber-950/35 px-4 py-3 text-xs text-amber-100">
        <strong>Authentication Disabled on Static Hosting:</strong> Sign-in requires the
        Next.js BFF route <code className="text-amber-200">POST /api/auth/login</code> and the
        FastAPI backend to verify Argon2id passwords, issue signed HS256 JWTs inside{" "}
        <code className="text-amber-200">HttpOnly; Secure; SameSite=Lax</code> cookies, and
        enforce Redis rate limits + server-side JWT revocation.
      </div>
      <h1 className="text-2xl font-bold text-white">Sign in — Backend Required</h1>
      <p className="text-sm leading-relaxed text-slate-300">
        To preserve security, this static GitHub Pages build deliberately does not accept
        passwords, simulate login, or store JWTs in <code>localStorage</code>. Run the full
        stack via Docker Compose or deploy the FastAPI + PostgreSQL 16 + Redis 7 backend with a
        Next.js server runtime (Vercel or Oracle Cloud Always Free).
      </p>
      <Link href="/" className="inline-block text-xs font-medium text-amber-300 hover:underline">
        ← Back to overview
      </Link>
    </main>
  );
}
