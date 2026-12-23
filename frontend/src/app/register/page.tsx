"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { FormEvent, useState } from "react";

import {
  ApiErrorPayload,
  Diet,
  formatApiError,
  SUPPORTED_ALLERGENS,
  SUPPORTED_CITIES,
  SUPPORTED_DIETS,
} from "@/lib/types";

export default function RegisterPage() {
  const router = useRouter();
  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [city, setCity] = useState("Bengaluru");
  const [diet, setDiet] = useState<Diet>("veg");
  const [selectedAllergens, setSelectedAllergens] = useState<string[]>([]);
  const [extraAllergensText, setExtraAllergensText] = useState("");
  const [budgetInr, setBudgetInr] = useState("");
  const [maxSpiceLevel, setMaxSpiceLevel] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  function toggleAllergen(tag: string) {
    setSelectedAllergens((prev) =>
      prev.includes(tag) ? prev.filter((item) => item !== tag) : [...prev, tag],
    );
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setErrorMessage(null);
    setSubmitting(true);

    const extraAllergens = extraAllergensText
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);

    const payload: Record<string, unknown> = {
      full_name: fullName,
      email,
      password,
      city,
      diet,
      allergens: [...selectedAllergens, ...extraAllergens],
    };

    if (budgetInr.trim() !== "") {
      payload.budget_inr = Number.parseInt(budgetInr, 10);
    }
    if (maxSpiceLevel.trim() !== "") {
      payload.max_spice_level = Number.parseInt(maxSpiceLevel, 10);
    }

    try {
      const response = await fetch("/api/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      const data = (await response.json().catch(() => null)) as ApiErrorPayload | null;
      if (!response.ok) {
        setErrorMessage(formatApiError(data, "Account creation failed. Please review your details."));
        return;
      }

      router.push("/profile");
      router.refresh();
    } catch {
      setErrorMessage("Network error while creating your account. Please try again.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main className="mx-auto max-w-2xl px-6 py-12">
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-6 shadow-sm">
        <h1 id="register-heading" className="text-2xl font-bold text-white">
          Create your Twiggy Genie account
        </h1>
        <p className="mt-1 text-sm text-slate-300">
          Set your dietary preferences and allergens. A default delivery address will be
          created at your selected city center.
        </p>

        {errorMessage && (
          <div
            role="alert"
            aria-live="polite"
            className="mt-4 rounded-lg border border-red-500/50 bg-red-950/60 px-4 py-3 text-sm text-red-200"
          >
            {errorMessage}
          </div>
        )}

        <form
          aria-labelledby="register-heading"
          method="post"
          onSubmit={handleSubmit}
          className="mt-6 space-y-6"
        >
          <div className="flex flex-col gap-1.5">
            <label htmlFor="reg-name" className="text-sm font-medium text-slate-200">
              Full name <span aria-hidden="true">*</span>
            </label>
            <input
              id="reg-name"
              name="full_name"
              type="text"
              autoComplete="name"
              enterKeyHint="next"
              required
              maxLength={120}
              value={fullName}
              onChange={(e) => setFullName(e.target.value)}
              className="min-h-12 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
            />
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor="reg-email" className="text-sm font-medium text-slate-200">
              Email address <span aria-hidden="true">*</span>
            </label>
            <input
              id="reg-email"
              name="email"
              type="email"
              autoComplete="username"
              spellCheck={false}
              enterKeyHint="next"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              className="min-h-12 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
            />
          </div>

          <div className="flex flex-col gap-1.5">
            <div className="flex items-center justify-between">
              <label htmlFor="reg-password" className="text-sm font-medium text-slate-200">
                Password <span aria-hidden="true">*</span>
              </label>
              <button
                type="button"
                aria-pressed={showPassword}
                aria-label={showPassword ? "Hide password" : "Show password"}
                onClick={() => setShowPassword((prev) => !prev)}
                className="text-xs font-medium text-amber-300 hover:text-amber-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              >
                {showPassword ? "Hide password" : "Show password"}
              </button>
            </div>
            <input
              id="reg-password"
              name="password"
              type={showPassword ? "text" : "password"}
              autoComplete="new-password"
              enterKeyHint="next"
              minLength={8}
              maxLength={128}
              required
              aria-describedby="reg-password-help"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="min-h-12 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
            />
            <p id="reg-password-help" className="text-xs text-slate-400">
              Use 8–128 characters with at least one uppercase letter, one lowercase letter,
              and one digit.
            </p>
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor="reg-city" className="text-sm font-medium text-slate-200">
              City <span aria-hidden="true">*</span>
            </label>
            <select
              id="reg-city"
              name="city"
              autoComplete="address-level2"
              required
              value={city}
              onChange={(e) => setCity(e.target.value)}
              className="min-h-12 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
            >
              {SUPPORTED_CITIES.map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>
          </div>

          <fieldset className="space-y-3 rounded-lg border border-slate-800 p-4">
            <legend className="px-1 text-sm font-medium text-slate-200">
              Dietary preference <span aria-hidden="true">*</span>
            </legend>
            <div className="grid gap-2.5 sm:grid-cols-2">
              {SUPPORTED_DIETS.map((option) => (
                <label
                  key={option.value}
                  htmlFor={`reg-diet-${option.value}`}
                  className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-slate-800 bg-slate-950/70 p-3 hover:border-slate-700"
                >
                  <input
                    id={`reg-diet-${option.value}`}
                    type="radio"
                    name="diet"
                    value={option.value}
                    checked={diet === option.value}
                    onChange={() => setDiet(option.value)}
                    className="mt-1 h-4 w-4 accent-amber-400"
                  />
                  <span>
                    <span className="block text-sm font-medium text-white">
                      {option.label}
                    </span>
                    <span className="block text-xs text-slate-400">
                      {option.description}
                    </span>
                  </span>
                </label>
              ))}
            </div>
          </fieldset>

          <fieldset className="space-y-3 rounded-lg border border-slate-800 p-4">
            <legend className="px-1 text-sm font-medium text-slate-200">
              Allergens (7 catalog-tracked tags)
            </legend>
            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3">
              {SUPPORTED_ALLERGENS.map((item) => (
                <label
                  key={item.value}
                  htmlFor={`reg-allergen-${item.value}`}
                  className="flex cursor-pointer items-center gap-2 rounded-lg border border-slate-800 bg-slate-950/70 px-3 py-2.5 text-sm text-slate-200"
                >
                  <input
                    id={`reg-allergen-${item.value}`}
                    type="checkbox"
                    name="allergens"
                    value={item.value}
                    checked={selectedAllergens.includes(item.value)}
                    onChange={() => toggleAllergen(item.value)}
                    className="h-4 w-4 accent-amber-400"
                  />
                  <span>{item.label}</span>
                </label>
              ))}
            </div>
            <div className="flex flex-col gap-1.5 pt-2">
              <label
                htmlFor="reg-extra-allergens"
                className="text-xs font-medium text-slate-300"
              >
                Other allergens (optional, comma-separated, e.g. fish, sesame)
              </label>
              <input
                id="reg-extra-allergens"
                name="extra_allergens"
                type="text"
                autoComplete="off"
                aria-describedby="reg-extra-allergens-help"
                value={extraAllergensText}
                onChange={(e) => setExtraAllergensText(e.target.value)}
                className="min-h-11 rounded-lg border border-slate-700 bg-slate-950 px-3 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              />
              <p id="reg-extra-allergens-help" className="text-xs text-slate-400">
                Unrecognized allergens are saved in your profile and enforced fail-closed
                because menu metadata lacks full ingredient lists.
              </p>
            </div>
          </fieldset>

          <div className="grid gap-4 sm:grid-cols-2">
            <div className="flex flex-col gap-1.5">
              <label htmlFor="reg-budget" className="text-sm font-medium text-slate-200">
                Default profile budget (INR, optional)
              </label>
              <input
                id="reg-budget"
                name="budget_inr"
                type="text"
                inputMode="numeric"
                pattern="[0-9]*"
                autoComplete="off"
                value={budgetInr}
                onChange={(e) => setBudgetInr(e.target.value)}
                className="min-h-12 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              />
            </div>

            <div className="flex flex-col gap-1.5">
              <label htmlFor="reg-spice" className="text-sm font-medium text-slate-200">
                Max spice level (0–5, optional)
              </label>
              <select
                id="reg-spice"
                name="max_spice_level"
                value={maxSpiceLevel}
                onChange={(e) => setMaxSpiceLevel(e.target.value)}
                className="min-h-12 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              >
                <option value="">No limit</option>
                {[0, 1, 2, 3, 4, 5].map((lvl) => (
                  <option key={lvl} value={String(lvl)}>
                    Level {lvl}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <button
            type="submit"
            disabled={submitting}
            className="min-h-12 w-full rounded-lg bg-amber-400 px-4 py-2.5 text-base font-semibold text-slate-950 transition hover:bg-amber-300 disabled:opacity-60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
          >
            {submitting ? "Creating account..." : "Create account"}
          </button>
        </form>

        <p className="mt-6 text-center text-sm text-slate-300">
          Already have an account?{" "}
          <Link
            href="/login"
            className="font-medium text-amber-300 hover:text-amber-200 underline"
          >
            Sign in
          </Link>
        </p>
      </div>
    </main>
  );
}
