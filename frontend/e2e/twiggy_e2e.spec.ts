import { expect, test } from "@playwright/test";

const BACKEND_URL = process.env.E2E_BACKEND_URL || "http://127.0.0.1:8100";

function uniqueEmail(prefix: string): string {
  const suffix = `${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
  return `${prefix}+${suffix}@e2e-twiggy.example.com`;
}

async function sendChat(page: import("@playwright/test").Page, text: string) {
  const composer = page.locator("#genie-composer");
  await expect(composer).toBeVisible();
  await expect(composer).toBeEnabled();
  await composer.fill(text);
  await page.getByRole("button", { name: "Send", exact: true }).click();
}

test.describe("Twiggy Genie — Full-Stack Chromium E2E (O-1)", () => {
  test("1. Registration, HttpOnly cookie, login, streaming chat, structured catalog, drift recovery, preview/reload/invalidation, order lifecycle, cancellation & JWT revocation", async ({
    page,
    context,
    request,
  }) => {
    const email = uniqueEmail("e2e_main");
    const password = "StrongE2EPassword123!";

    // --- 1. Registration ---
    await page.goto("/register");
    await page.locator("#reg-name").fill("Priya E2E");
    await page.locator("#reg-email").fill(email);
    await page.locator("#reg-password").fill(password);
    await page.locator("#reg-city").selectOption("Bengaluru");
    await page.locator("#reg-diet-nonveg").check();
    await page.getByRole("button", { name: /create account/i }).click();

    await expect(page).toHaveURL(/\/genie$/);
    await expect(page.getByText(/What are you craving today, Priya/i)).toBeVisible();

    // --- 2. HttpOnly Authentication Cookie + Zero Browser Storage Token verification (A-11) ---
    const storageSnapshot = await page.evaluate(() => ({
      cookie: document.cookie,
      localStorage: JSON.stringify(window.localStorage),
      sessionStorage: JSON.stringify(window.sessionStorage),
    }));
    expect(storageSnapshot.cookie).not.toContain("twiggy_access_token");
    expect(storageSnapshot.cookie).not.toContain("eyJ");
    expect(storageSnapshot.localStorage).not.toContain("twiggy_access_token");
    expect(storageSnapshot.localStorage).not.toContain("eyJ");
    expect(storageSnapshot.sessionStorage).not.toContain("twiggy_access_token");
    expect(storageSnapshot.sessionStorage).not.toContain("eyJ");

    const cookies = await context.cookies();
    const authCookie = cookies.find((c) => c.name === "twiggy_access_token");
    expect(authCookie).toBeTruthy();
    expect(authCookie?.httpOnly).toBe(true);
    expect(authCookie?.sameSite).toBe("Lax");

    // --- 3. Sign out & re-login through /login ---
    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(page).toHaveURL(/\/login$/);

    await page.locator("#login-email").fill(email);
    await page.locator("#login-password").fill(password);
    await page.getByRole("button", { name: /^sign in$/i }).click();
    await expect(page).toHaveURL(/\/genie$/);
    await expect(page.getByText("Twiggy Genie").first()).toBeVisible();

    // Capture live JWT cookie value to test server-side revocation at the end.
    const loggedInCookies = await context.cookies();
    const activeToken = loggedInCookies.find((c) => c.name === "twiggy_access_token")?.value;
    expect(activeToken).toBeTruthy();

    // --- 4. Streaming Genie chat + Structured Catalogue Actions ---
    await sendChat(page, "Show me South Indian restaurants in Bengaluru");
    await expect(page.getByText(/Here are matching restaurants in Bengaluru/i)).toBeVisible();

    const restaurantList = page.getByRole("list", { name: "Matching restaurants" });
    await expect(restaurantList).toBeVisible();
    // Click structured "View menu" on first open restaurant (direct BFF call, no injected user prompt).
    const openCard = restaurantList
      .locator("li")
      .filter({ hasText: "Open" })
      .first();
    await openCard.getByRole("button", { name: "View menu" }).click();

    const menuSection = page.locator('section[aria-label^="Menu for "]').first();
    await expect(menuSection).toBeVisible();

    // Add a nonveg dish first to test Cart/Profile drift!
    const nonvegRow = menuSection
      .locator("li")
      .filter({ hasText: /nonveg/i })
      .first();
    await expect(nonvegRow).toBeVisible();
    await nonvegRow.getByRole("button", { name: "Add", exact: true }).click();

    const cartSection = page.getByRole("region", { name: "Live cart" });
    await expect(cartSection).toContainText("1×");

    // --- 5. Cart/Profile Drift & Incompatible-Item Removal ---
    await page.getByRole("link", { name: /Profile & Preferences/i }).click();
    await expect(page).toHaveURL(/\/profile$/);
    await page.locator("#prof-diet-veg").check();
    await page.getByRole("button", { name: "Save preferences", exact: true }).click();
    await expect(
      page.getByRole("link", { name: "Review cart in Genie" }),
    ).toBeVisible();

    // Return to Genie -> cart flags incompatible item -> click "Remove incompatible items".
    await page.goto("/genie");
    const driftedCart = page.getByRole("region", { name: "Live cart" });
    await expect(
      driftedCart.getByText(/One or more items in your cart are incompatible/i),
    ).toBeVisible();
    await driftedCart
      .getByRole("button", { name: "Remove incompatible items" })
      .click();
    await expect(driftedCart.getByText(/Your cart is empty/i)).toBeVisible();

    // --- 6. Add a safe veg dish via structured menu action & create Order Preview ---
    await sendChat(page, "Show me South Indian restaurants in Bengaluru");
    const openCard2 = page
      .getByRole("list", { name: "Matching restaurants" })
      .last()
      .locator("li")
      .filter({ hasText: "Open" })
      .first();
    await openCard2.getByRole("button", { name: "View menu" }).click();

    const menuSection2 = page.locator('section[aria-label^="Menu for "]').last();
    await expect(menuSection2).toBeVisible();
    const vegRow = menuSection2
      .locator("li")
      .filter({ hasNotText: /nonveg|egg/i })
      .first();
    await expect(vegRow).toBeVisible();
    await vegRow.getByRole("button", { name: "Add", exact: true }).click();
    await expect(page.getByRole("region", { name: "Live cart" })).toContainText("1×");

    // Trigger Order Preview through Genie -> ConfirmationCard appears.
    await sendChat(page, "Preview my order");
    const previewCard = page
      .getByRole("region", { name: "Order preview and confirmation" })
      .last();
    await expect(previewCard).toBeVisible();
    await expect(previewCard).toContainText("Order Preview");
    await expect(
      previewCard.getByRole("button", { name: "Confirm Order", exact: true }),
    ).toBeEnabled();

    // --- 7. Browser reload with VALID pending confirmation ---
    await page.reload();
    const restoredPreview = page
      .getByRole("region", { name: "Order preview and confirmation" })
      .last();
    await expect(restoredPreview).toBeVisible();
    await expect(restoredPreview).toContainText("Order Preview");
    await expect(
      restoredPreview.getByRole("button", { name: "Confirm Order", exact: true }),
    ).toBeEnabled();
    // Ensure cart_snapshot_hash never leaks into DOM!
    expect(await page.content()).not.toContain("cart_snapshot_hash");

    // --- 8. Mutate cart to INVALIDATE pending confirmation, then reload ---
    // Add the same veg dish again via authenticated BFF from the browser page context to mutate cart.
    const addAgainOk = await page.evaluate(async () => {
      const cartRes = await fetch("/api/cart");
      const cart = await cartRes.json();
      const dishId = cart.items[0].dish_id;
      const res = await fetch("/api/cart/items", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dish_id: dishId, quantity: 1 }),
      });
      return res.ok;
    });
    expect(addAgainOk).toBe(true);

    await page.reload();
    const invalidatedPreview = page
      .getByRole("region", { name: "Order preview and confirmation" })
      .last();
    await expect(invalidatedPreview).toBeVisible();
    await expect(invalidatedPreview).toContainText(/Preview expired/i);
    await expect(
      invalidatedPreview.getByRole("button", { name: "Preview expired", exact: true }),
    ).toBeDisabled();

    // --- 9. Fresh Preview -> Explicit Order Confirmation -> Receipt Restoration ---
    await sendChat(page, "Preview my order");
    const freshPreview = page
      .getByRole("region", { name: "Order preview and confirmation" })
      .last();
    await expect(freshPreview).toContainText("Order Preview");
    await freshPreview.getByRole("button", { name: "Confirm Order", exact: true }).click();

    const receipt = page.getByRole("region", { name: "Order placed confirmation" }).last();
    await expect(receipt).toBeVisible();
    await expect(receipt).toContainText("Order Placed Successfully");

    // Reload browser -> placed-order receipt restores cleanly!
    await page.reload();
    await expect(
      page.getByRole("region", { name: "Order placed confirmation" }).last(),
    ).toBeVisible();

    // --- 10. Order Tracking & Permitted Cancellation ---
    await page.getByRole("tab", { name: /Orders/i }).click();
    const orderPanel = page.getByRole("region", { name: "Order tracking" });
    await expect(orderPanel).toBeVisible();
    await expect(orderPanel.getByRole("list", { name: "Order progress" })).toBeVisible();
    await orderPanel.getByRole("button", { name: "Cancel Order", exact: true }).click();
    await expect(orderPanel.getByText(/This order was cancelled/i)).toBeVisible();

    // --- 11. Logout & Backend JWT Revocation ---
    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(page).toHaveURL(/\/login$/);

    // Replaying the captured JWT directly against BOTH REST and MCP MUST return HTTP 401!
    const restReplay = await request.get(`${BACKEND_URL}/api/auth/me`, {
      headers: { Authorization: `Bearer ${activeToken}` },
    });
    expect(restReplay.status()).toBe(401);

    const mcpReplay = await request.post(`${BACKEND_URL}/mcp`, {
      headers: {
        Authorization: `Bearer ${activeToken}`,
        Accept: "application/json, text/event-stream",
      },
      data: { jsonrpc: "2.0", id: 1, method: "tools/list", params: {} },
    });
    expect(mcpReplay.status()).toBe(401);
  });

  test("2. Allergy disclosure: declining permanent persistence, cross-conversation isolation & explicit permanent consent", async ({
    page,
  }) => {
    const email = uniqueEmail("e2e_allergy");
    const password = "StrongE2EPassword123!";

    // Register fresh nonveg user in Bengaluru.
    await page.goto("/register");
    await page.locator("#reg-name").fill("Aarav Allergy");
    await page.locator("#reg-email").fill(email);
    await page.locator("#reg-password").fill(password);
    await page.locator("#reg-city").selectOption("Bengaluru");
    await page.locator("#reg-diet-nonveg").check();
    await page.getByRole("button", { name: /create account/i }).click();
    await expect(page).toHaveURL(/\/genie$/);

    // --- Part A: Disclose sesame allergy in Conv 1 -> DECLINE permanent persistence ---
    await sendChat(page, "I am allergic to sesame. Can I order sesame noodles?");
    const consentRegion = page.getByRole("region", {
      name: "Permanent allergy profile consent",
    });
    await expect(consentRegion).toBeVisible();
    await expect(consentRegion).toContainText("sesame");
    await consentRegion.getByRole("button", { name: "Keep for this chat only" }).click();
    await expect(consentRegion).toHaveCount(0);

    // Confirm profile was NOT mutated (unsupported_allergens stays empty).
    const profileAfterDecline = await page.evaluate(async () => {
      const res = await fetch("/api/auth/me");
      return res.json();
    });
    expect(profileAfterDecline.unsupported_allergens).toEqual([]);

    // --- Part B: Cross-conversation isolation — Conv 2 does NOT inherit declined sesame restriction ---
    await page.getByRole("button", { name: "+ New conversation" }).click();
    await sendChat(page, "Add dish D0001");
    await expect(page.getByText(/Added the item to your cart/i)).toBeVisible();
    await expect(page.getByRole("region", { name: "Live cart" })).toContainText("1×");

    // Clear cart so we start cleanly for permanent fish consent test.
    await page.getByRole("region", { name: "Live cart" }).getByRole("button", { name: "Clear cart" }).click();
    await expect(page.getByRole("region", { name: "Live cart" })).toContainText(/Your cart is empty/i);

    // --- Part C: Disclose fish allergy -> EXPLICIT PERMANENT CONSENT -> enforced in brand-new Conv 3 ---
    await sendChat(page, "I am severely allergic to fish. Can I order Fish Fry?");
    await expect(consentRegion).toBeVisible();
    await expect(consentRegion).toContainText("fish");
    await consentRegion.getByRole("button", { name: "Save to my profile" }).click();
    await expect(consentRegion).toHaveCount(0);

    // Verify permanent profile now contains "fish".
    const profileAfterAccept = await page.evaluate(async () => {
      const res = await fetch("/api/auth/me");
      return res.json();
    });
    expect(profileAfterAccept.unsupported_allergens).toContain("fish");

    // Open brand-new Conv 3 -> attempting to add a dish fails closed with ALLERGEN_UNVERIFIABLE!
    await page.getByRole("button", { name: "+ New conversation" }).click();
    await sendChat(page, "Add dish D0001");
    await expect(page.getByText(/ALLERGEN_UNVERIFIABLE/i)).toBeVisible();
    await expect(page.getByRole("region", { name: "Live cart" })).toContainText(/Your cart is empty/i);
  });
});
