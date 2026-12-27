"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { FormEvent, useCallback, useEffect, useState } from "react";

import {
  ApiErrorPayload,
  CartState,
  CITY_CENTROIDS,
  DeliveryAddress,
  Diet,
  formatApiError,
  SUPPORTED_ALLERGENS,
  SUPPORTED_CITIES,
  SUPPORTED_DIETS,
  UserProfile,
} from "@/lib/types";

export default function ProfilePage() {
  const router = useRouter();

  const [loading, setLoading] = useState(true);
  const [profile, setProfile] = useState<UserProfile | null>(null);
  const [addresses, setAddresses] = useState<DeliveryAddress[]>([]);

  // Profile form state
  const [fullName, setFullName] = useState("");
  const [diet, setDiet] = useState<Diet>("veg");
  const [city, setCity] = useState("Bengaluru");
  const [allergens, setAllergens] = useState<string[]>([]);
  const [unsupportedText, setUnsupportedText] = useState("");
  const [budgetInr, setBudgetInr] = useState("");
  const [maxSpiceLevel, setMaxSpiceLevel] = useState("");
  const [savingProfile, setSavingProfile] = useState(false);
  const [profileStatus, setProfileStatus] = useState<string | null>(null);
  const [profileError, setProfileError] = useState<string | null>(null);
  const [cartDriftWarning, setCartDriftWarning] = useState<string | null>(null);

  // Address form state
  const [editingAddressId, setEditingAddressId] = useState<string | null>(null);
  const [addrLabel, setAddrLabel] = useState("");
  const [addrLine, setAddrLine] = useState("");
  const [addrCity, setAddrCity] = useState("Bengaluru");
  const [addrLat, setAddrLat] = useState(String(CITY_CENTROIDS.Bengaluru.lat));
  const [addrLng, setAddrLng] = useState(String(CITY_CENTROIDS.Bengaluru.lng));
  const [addrDefault, setAddrDefault] = useState(false);
  const [savingAddress, setSavingAddress] = useState(false);
  const [addressStatus, setAddressStatus] = useState<string | null>(null);
  const [addressError, setAddressError] = useState<string | null>(null);

  const loadAccountData = useCallback(async () => {
    setLoading(true);
    try {
      const [profileRes, addrRes] = await Promise.all([
        fetch("/api/profile", { cache: "no-store" }),
        fetch("/api/profile/addresses", { cache: "no-store" }),
      ]);

      if (profileRes.status === 401 || addrRes.status === 401) {
        router.replace("/login");
        return;
      }

      if (!profileRes.ok || !addrRes.ok) {
        setProfileError("Unable to load profile data right now.");
        return;
      }

      const loadedProfile = (await profileRes.json()) as UserProfile;
      const loadedAddresses = (await addrRes.json()) as {
        addresses: DeliveryAddress[];
      };

      setProfile(loadedProfile);
      setFullName(loadedProfile.full_name);
      setDiet(loadedProfile.diet);
      setCity(loadedProfile.city);
      setAllergens(loadedProfile.allergens);
      setUnsupportedText(loadedProfile.unsupported_allergens.join(", "));
      setBudgetInr(
        loadedProfile.budget_inr !== null ? String(loadedProfile.budget_inr) : "",
      );
      setMaxSpiceLevel(
        loadedProfile.max_spice_level !== null
          ? String(loadedProfile.max_spice_level)
          : "",
      );

      setAddresses(loadedAddresses.addresses);
      setAddrCity(loadedProfile.city);
      const centroid = CITY_CENTROIDS[loadedProfile.city] ?? CITY_CENTROIDS.Bengaluru;
      setAddrLat(String(centroid.lat));
      setAddrLng(String(centroid.lng));
    } catch {
      setProfileError("Network error while loading profile.");
    } finally {
      setLoading(false);
    }
  }, [router]);

  useEffect(() => {
    void loadAccountData();
  }, [loadAccountData]);

  function toggleAllergen(tag: string) {
    setAllergens((prev) =>
      prev.includes(tag) ? prev.filter((item) => item !== tag) : [...prev, tag],
    );
  }

  async function handleSaveProfile(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setProfileError(null);
    setProfileStatus(null);
    setSavingProfile(true);

    const parsedUnsupported = unsupportedText
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);

    const payload = {
      full_name: fullName,
      diet,
      city,
      allergens,
      unsupported_allergens: parsedUnsupported,
      budget_inr: budgetInr.trim() === "" ? null : Number.parseInt(budgetInr, 10),
      max_spice_level:
        maxSpiceLevel.trim() === "" ? null : Number.parseInt(maxSpiceLevel, 10),
    };

    try {
      const response = await fetch("/api/profile", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (response.status === 401) {
        router.replace("/login");
        return;
      }

      const data = await response.json().catch(() => null);
      if (!response.ok) {
        setProfileError(
          formatApiError(data as ApiErrorPayload | null, "Failed to update profile."),
        );
        return;
      }

      const updated = data as UserProfile;
      setProfile(updated);
      setAllergens(updated.allergens);
      setUnsupportedText(updated.unsupported_allergens.join(", "));
      setProfileStatus("Profile preferences saved.");

      // Check whether any existing cart items became incompatible after profile update (F-10).
      setCartDriftWarning(null);
      const cartRes = await fetch("/api/cart", { cache: "no-store" }).catch(() => null);
      if (cartRes && cartRes.ok) {
        const cartData = (await cartRes.json().catch(() => null)) as CartState | null;
        if (cartData && cartData.items.length > 0 && !cartData.all_items_safe) {
          const unsafeCount = cartData.items.filter((i) => !i.safe_for_user).length;
          setCartDriftWarning(
            `${unsafeCount} item(s) currently in your cart are no longer compatible with your updated dietary/allergen profile. Open Genie to remove them before ordering.`,
          );
        }
      }
    } catch {
      setProfileError("Network error while saving profile.");
    } finally {
      setSavingProfile(false);
    }
  }

  function resetAddressForm(defaultCity: string) {
    setEditingAddressId(null);
    setAddrLabel("");
    setAddrLine("");
    setAddrCity(defaultCity);
    const centroid = CITY_CENTROIDS[defaultCity] ?? CITY_CENTROIDS.Bengaluru;
    setAddrLat(String(centroid.lat));
    setAddrLng(String(centroid.lng));
    setAddrDefault(false);
  }

  function startEditAddress(addr: DeliveryAddress) {
    setEditingAddressId(addr.id);
    setAddrLabel(addr.label);
    setAddrLine(addr.address_line);
    setAddrCity(addr.city);
    setAddrLat(String(addr.lat));
    setAddrLng(String(addr.lng));
    setAddrDefault(addr.is_default);
    setAddressError(null);
    setAddressStatus(null);
  }

  async function refreshAddresses() {
    const res = await fetch("/api/profile/addresses", { cache: "no-store" });
    if (res.status === 401) {
      router.replace("/login");
      return;
    }
    if (res.ok) {
      const data = (await res.json()) as { addresses: DeliveryAddress[] };
      setAddresses(data.addresses);
    }
  }

  async function handleSaveAddress(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setAddressError(null);
    setAddressStatus(null);
    setSavingAddress(true);

    const payload = {
      label: addrLabel,
      address_line: addrLine,
      city: addrCity,
      lat: Number.parseFloat(addrLat),
      lng: Number.parseFloat(addrLng),
      is_default: addrDefault,
    };

    const url = editingAddressId
      ? `/api/profile/addresses/${editingAddressId}`
      : "/api/profile/addresses";
    const method = editingAddressId ? "PUT" : "POST";

    try {
      const response = await fetch(url, {
        method,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (response.status === 401) {
        router.replace("/login");
        return;
      }

      const data = await response.json().catch(() => null);
      if (!response.ok) {
        setAddressError(
          formatApiError(data as ApiErrorPayload | null, "Failed to save delivery address."),
        );
        return;
      }

      await refreshAddresses();
      resetAddressForm(city);
      setAddressStatus(
        editingAddressId ? "Delivery address updated." : "Delivery address added.",
      );
    } catch {
      setAddressError("Network error while saving address.");
    } finally {
      setSavingAddress(false);
    }
  }

  async function handleSetDefault(addressId: string) {
    setAddressError(null);
    setAddressStatus(null);
    const response = await fetch(`/api/profile/addresses/${addressId}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ is_default: true }),
    });
    if (response.status === 401) {
      router.replace("/login");
      return;
    }
    if (!response.ok) {
      const data = (await response.json().catch(() => null)) as ApiErrorPayload | null;
      setAddressError(formatApiError(data, "Unable to update default address."));
      return;
    }
    await refreshAddresses();
    setAddressStatus("Default delivery address updated.");
  }

  async function handleDeleteAddress(addressId: string) {
    setAddressError(null);
    setAddressStatus(null);
    const response = await fetch(`/api/profile/addresses/${addressId}`, {
      method: "DELETE",
    });
    if (response.status === 401) {
      router.replace("/login");
      return;
    }
    if (!response.ok) {
      const data = (await response.json().catch(() => null)) as ApiErrorPayload | null;
      setAddressError(formatApiError(data, "Unable to delete delivery address."));
      return;
    }
    if (editingAddressId === addressId) {
      resetAddressForm(city);
    }
    await refreshAddresses();
    setAddressStatus("Delivery address deleted.");
  }

  async function handleLogout() {
    await fetch("/api/auth/logout", { method: "POST" });
    router.push("/login");
    router.refresh();
  }

  if (loading) {
    return (
      <main className="mx-auto max-w-4xl px-6 py-12">
        <p role="status" className="text-sm text-slate-300">
          Loading your account profile...
        </p>
      </main>
    );
  }

  if (!profile) {
    return (
      <main className="mx-auto max-w-4xl px-6 py-12">
        <div role="alert" className="rounded-lg border border-red-500/50 bg-red-950/60 p-4 text-sm text-red-200">
          {profileError ?? "Please sign in to view your profile."}
        </div>
      </main>
    );
  }

  return (
    <main className="mx-auto max-w-4xl space-y-8 px-6 py-10">
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-slate-800 pb-6">
        <div>
          <h1 className="text-3xl font-bold text-white">Account &amp; Safety Profile</h1>
          <p className="mt-1 text-sm text-slate-300">Signed in as {profile.email}</p>
        </div>
        <button
          type="button"
          onClick={handleLogout}
          className="min-h-11 rounded-lg border border-slate-700 px-4 py-2 text-sm font-medium text-slate-200 transition hover:border-red-400 hover:text-red-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
        >
          Sign out
        </button>
      </div>

      <section
        aria-labelledby="preferences-heading"
        className="rounded-xl border border-slate-800 bg-slate-900/70 p-6"
      >
        <h2 id="preferences-heading" className="text-xl font-semibold text-white">
          Dietary, Allergen &amp; Spending Preferences
        </h2>

        {profileError && (
          <div
            role="alert"
            aria-live="polite"
            className="mt-4 rounded-lg border border-red-500/50 bg-red-950/60 px-4 py-3 text-sm text-red-200"
          >
            {profileError}
          </div>
        )}
        {profileStatus && (
          <div
            role="status"
            aria-live="polite"
            className="mt-4 rounded-lg border border-emerald-500/50 bg-emerald-950/60 px-4 py-3 text-sm text-emerald-200"
          >
            {profileStatus}
          </div>
        )}
        {cartDriftWarning && (
          <div
            role="alert"
            aria-live="polite"
            className="mt-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-500/50 bg-amber-950/60 px-4 py-3 text-sm text-amber-100"
          >
            <span>{cartDriftWarning}</span>
            <Link
              href="/genie"
              className="rounded-md bg-amber-400 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-amber-300"
            >
              Review cart in Genie
            </Link>
          </div>
        )}

        <form
          aria-labelledby="preferences-heading"
          method="post"
          onSubmit={handleSaveProfile}
          className="mt-6 space-y-6"
        >
          <div className="grid gap-4 sm:grid-cols-2">
            <div className="flex flex-col gap-1.5">
              <label htmlFor="prof-name" className="text-sm font-medium text-slate-200">
                Full name <span aria-hidden="true">*</span>
              </label>
              <input
                id="prof-name"
                name="full_name"
                type="text"
                autoComplete="name"
                required
                maxLength={120}
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                className="min-h-12 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              />
            </div>

            <div className="flex flex-col gap-1.5">
              <label htmlFor="prof-city" className="text-sm font-medium text-slate-200">
                City <span aria-hidden="true">*</span>
              </label>
              <select
                id="prof-city"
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
          </div>

          <fieldset className="space-y-3 rounded-lg border border-slate-800 p-4">
            <legend className="px-1 text-sm font-medium text-slate-200">
              Dietary preference
            </legend>
            <div className="grid gap-2.5 sm:grid-cols-2">
              {SUPPORTED_DIETS.map((option) => (
                <label
                  key={option.value}
                  htmlFor={`prof-diet-${option.value}`}
                  className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-slate-800 bg-slate-950/70 p-3"
                >
                  <input
                    id={`prof-diet-${option.value}`}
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
              Tracked catalog allergens
            </legend>
            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
              {SUPPORTED_ALLERGENS.map((item) => (
                <label
                  key={item.value}
                  htmlFor={`prof-allergen-${item.value}`}
                  className="flex cursor-pointer items-center gap-2 rounded-lg border border-slate-800 bg-slate-950/70 px-3 py-2.5 text-sm text-slate-200"
                >
                  <input
                    id={`prof-allergen-${item.value}`}
                    type="checkbox"
                    name="allergens"
                    value={item.value}
                    checked={allergens.includes(item.value)}
                    onChange={() => toggleAllergen(item.value)}
                    className="h-4 w-4 accent-amber-400"
                  />
                  <span>{item.label}</span>
                </label>
              ))}
            </div>

            <div className="flex flex-col gap-1.5 pt-2">
              <label
                htmlFor="prof-unsupported-allergens"
                className="text-sm font-medium text-amber-200"
              >
                Unsupported / unverifiable allergens (comma-separated)
              </label>
              <input
                id="prof-unsupported-allergens"
                name="unsupported_allergens"
                type="text"
                autoComplete="off"
                aria-describedby="prof-unsupported-help"
                value={unsupportedText}
                onChange={(e) => setUnsupportedText(e.target.value)}
                className="min-h-11 rounded-lg border border-slate-700 bg-slate-950 px-3 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              />
              <p id="prof-unsupported-help" className="text-xs text-slate-400">
                Menu records only track the 7 allergens above and have no ingredient lists.
                Any allergen listed here (e.g. fish, sesame) is preserved and enforced
                fail-closed so unverifiable dishes are never marked safe.
              </p>
            </div>
          </fieldset>

          <div className="grid gap-4 sm:grid-cols-2">
            <div className="flex flex-col gap-1.5">
              <label htmlFor="prof-budget" className="text-sm font-medium text-slate-200">
                Persistent profile budget (INR, leave blank for none)
              </label>
              <input
                id="prof-budget"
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
              <label htmlFor="prof-spice" className="text-sm font-medium text-slate-200">
                Max spice level (0–5)
              </label>
              <select
                id="prof-spice"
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
            disabled={savingProfile}
            className="min-h-12 rounded-lg bg-amber-400 px-5 py-2.5 text-base font-semibold text-slate-950 transition hover:bg-amber-300 disabled:opacity-60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
          >
            {savingProfile ? "Saving preferences..." : "Save preferences"}
          </button>
        </form>
      </section>

      <section
        aria-labelledby="addresses-heading"
        className="rounded-xl border border-slate-800 bg-slate-900/70 p-6"
      >
        <h2 id="addresses-heading" className="text-xl font-semibold text-white">
          Saved Delivery Addresses
        </h2>

        {addressError && (
          <div
            role="alert"
            aria-live="polite"
            className="mt-4 rounded-lg border border-red-500/50 bg-red-950/60 px-4 py-3 text-sm text-red-200"
          >
            {addressError}
          </div>
        )}
        {addressStatus && (
          <div
            role="status"
            aria-live="polite"
            className="mt-4 rounded-lg border border-emerald-500/50 bg-emerald-950/60 px-4 py-3 text-sm text-emerald-200"
          >
            {addressStatus}
          </div>
        )}

        <div className="mt-4 space-y-3">
          {addresses.length === 0 ? (
            <p className="text-sm text-slate-400">
              No saved delivery addresses yet. Add one below.
            </p>
          ) : (
            addresses.map((addr) => (
              <div
                key={addr.id}
                className="flex flex-wrap items-start justify-between gap-4 rounded-lg border border-slate-800 bg-slate-950/70 p-4"
              >
                <div className="space-y-1">
                  <div className="flex items-center gap-2">
                    <span className="font-semibold text-white">{addr.label}</span>
                    {addr.is_default && (
                      <span className="rounded-full bg-emerald-500/20 px-2.5 py-0.5 text-xs font-medium text-emerald-300">
                        Default
                      </span>
                    )}
                  </div>
                  <p className="text-sm text-slate-300">{addr.address_line}</p>
                  <p className="font-mono text-xs text-slate-400">
                    {addr.city} ({addr.lat.toFixed(5)}, {addr.lng.toFixed(5)})
                  </p>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  {!addr.is_default && (
                    <button
                      type="button"
                      onClick={() => void handleSetDefault(addr.id)}
                      className="rounded-md border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-200 hover:border-emerald-400 hover:text-emerald-200"
                    >
                      Set default
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => startEditAddress(addr)}
                    className="rounded-md border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-200 hover:border-amber-400 hover:text-amber-200"
                  >
                    Edit
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleDeleteAddress(addr.id)}
                    className="rounded-md border border-slate-700 px-3 py-1.5 text-xs font-medium text-red-300 hover:border-red-400 hover:text-red-200"
                  >
                    Delete
                  </button>
                </div>
              </div>
            ))
          )}
        </div>

        <form
          aria-labelledby="address-form-heading"
          method="post"
          onSubmit={handleSaveAddress}
          className="mt-6 space-y-4 border-t border-slate-800 pt-6"
        >
          <div className="flex items-center justify-between">
            <h3 id="address-form-heading" className="text-base font-semibold text-white">
              {editingAddressId ? "Edit delivery address" : "Add a delivery address"}
            </h3>
            {editingAddressId && (
              <button
                type="button"
                onClick={() => resetAddressForm(city)}
                className="text-xs font-medium text-slate-400 hover:text-white"
              >
                Cancel editing
              </button>
            )}
          </div>

          <div className="grid gap-4 sm:grid-cols-2">
            <div className="flex flex-col gap-1.5">
              <label htmlFor="addr-label" className="text-sm font-medium text-slate-200">
                Label <span aria-hidden="true">*</span>
              </label>
              <input
                id="addr-label"
                name="label"
                type="text"
                required
                maxLength={64}
                placeholder="Home, Office, Hostel"
                value={addrLabel}
                onChange={(e) => setAddrLabel(e.target.value)}
                className="min-h-11 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              />
            </div>

            <div className="flex flex-col gap-1.5">
              <label htmlFor="addr-city" className="text-sm font-medium text-slate-200">
                City <span aria-hidden="true">*</span>
              </label>
              <select
                id="addr-city"
                name="city"
                autoComplete="address-level2"
                required
                value={addrCity}
                onChange={(e) => {
                  const nextCity = e.target.value;
                  setAddrCity(nextCity);
                  const centroid = CITY_CENTROIDS[nextCity];
                  if (centroid && !editingAddressId) {
                    setAddrLat(String(centroid.lat));
                    setAddrLng(String(centroid.lng));
                  }
                }}
                className="min-h-11 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              >
                {SUPPORTED_CITIES.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div className="flex flex-col gap-1.5">
            <label htmlFor="addr-line" className="text-sm font-medium text-slate-200">
              Street address <span aria-hidden="true">*</span>
            </label>
            <textarea
              id="addr-line"
              name="address_line"
              autoComplete="street-address"
              required
              maxLength={300}
              rows={2}
              value={addrLine}
              onChange={(e) => setAddrLine(e.target.value)}
              className="rounded-lg border border-slate-700 bg-slate-950 px-3.5 py-2.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
            />
          </div>

          <div className="grid gap-4 sm:grid-cols-2">
            <div className="flex flex-col gap-1.5">
              <label htmlFor="addr-lat" className="text-sm font-medium text-slate-200">
                Latitude (-90 to 90) <span aria-hidden="true">*</span>
              </label>
              <input
                id="addr-lat"
                name="lat"
                type="text"
                inputMode="decimal"
                required
                value={addrLat}
                onChange={(e) => setAddrLat(e.target.value)}
                className="min-h-11 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              />
            </div>

            <div className="flex flex-col gap-1.5">
              <label htmlFor="addr-lng" className="text-sm font-medium text-slate-200">
                Longitude (-180 to 180) <span aria-hidden="true">*</span>
              </label>
              <input
                id="addr-lng"
                name="lng"
                type="text"
                inputMode="decimal"
                required
                value={addrLng}
                onChange={(e) => setAddrLng(e.target.value)}
                className="min-h-11 rounded-lg border border-slate-700 bg-slate-950 px-3.5 text-base text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              />
            </div>
          </div>

          <label
            htmlFor="addr-default"
            className="flex cursor-pointer items-center gap-2 text-sm text-slate-200"
          >
            <input
              id="addr-default"
              type="checkbox"
              name="is_default"
              checked={addrDefault}
              onChange={(e) => setAddrDefault(e.target.checked)}
              className="h-4 w-4 accent-amber-400"
            />
            <span>Make this my default delivery address</span>
          </label>

          <button
            type="submit"
            disabled={savingAddress}
            className="min-h-11 rounded-lg bg-amber-400 px-5 py-2 text-sm font-semibold text-slate-950 transition hover:bg-amber-300 disabled:opacity-60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
          >
            {savingAddress
              ? "Saving address..."
              : editingAddressId
                ? "Update address"
                : "Save address"}
          </button>
        </form>
      </section>
    </main>
  );
}
