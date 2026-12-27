import { expect, test } from "@playwright/test";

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

test.describe("Twiggy Genie — Multi-Tab Cart Optimistic Concurrency E2E (Wave 4A.1)", () => {
  test("two browser tabs cannot silently overwrite each other; stale tab receives 409 conflict banner, refreshes authoritative cart, and can continue", async ({
    page: tab1,
    context,
  }) => {
    const email = uniqueEmail("e2e_cart_race");
    const password = "StrongE2EPassword123!";

    // 1. Register user in Tab 1 and load a restaurant menu with safe dishes.
    await tab1.goto("/register");
    await tab1.locator("#reg-name").fill("Kiran Concurrency");
    await tab1.locator("#reg-email").fill(email);
    await tab1.locator("#reg-password").fill(password);
    await tab1.locator("#reg-city").selectOption("Bengaluru");
    await tab1.locator("#reg-diet-veg").check();
    await tab1.getByRole("button", { name: /create account/i }).click();
    await expect(tab1).toHaveURL(/\/genie$/);

    await sendChat(tab1, "Show me South Indian restaurants in Bengaluru");
    const restaurantList = tab1.getByRole("list", { name: "Matching restaurants" });
    await expect(restaurantList).toBeVisible();
    await restaurantList
      .locator("li")
      .filter({ hasText: "Open" })
      .first()
      .getByRole("button", { name: "View menu" })
      .click();

    const menu1 = tab1.locator('section[aria-label^="Menu for "]').first();
    await expect(menu1).toBeVisible();

    // Add first safe dish in Tab 1 so cart exists with 1 item (version >= 2).
    const addButtons1 = menu1.getByRole("button", { name: "Add", exact: true });
    await expect(addButtons1.first()).toBeVisible();
    await addButtons1.first().click();

    const cart1 = tab1.locator('section[aria-label="Live cart"]');
    await expect(cart1.getByText(/1 item/i)).toBeVisible();

    // 2. Open Tab 2 in the SAME authenticated session — both tabs now hold the exact same cart version!
    const tab2 = await context.newPage();
    await tab2.goto("/genie");
    const cart2 = tab2.locator('section[aria-label="Live cart"]');
    await expect(cart2.getByText(/1 item/i)).toBeVisible();

    // 3. Tab 1 mutates the cart (adds a second unit/dish) -> backend increments Cart.version!
    await addButtons1.first().click();
    await expect(cart1.getByText(/2 items/i)).toBeVisible();

    // 4. Tab 2 still has the STALE cart version in memory and clicks "Clear cart"!
    //    Backend MUST reject with 409 CART_VERSION_CONFLICT so Tab 2 cannot silently wipe Tab 1's update!
    const clearResponsePromise = tab2.waitForResponse(
      (res) => res.url().includes("/api/cart") && res.request().method() === "DELETE",
    );
    await cart2.getByRole("button", { name: "Clear cart" }).click();
    const clearResponse = await clearResponsePromise;
    expect(clearResponse.status()).toBe(409);

    // 5. Verify Tab 2 displays the non-blocking conflict banner AND refreshes to show Tab 1's 2 items (NOT cleared!).
    const conflictBanner = tab2.getByTestId("cart-conflict-banner");
    await expect(conflictBanner).toBeVisible();
    await expect(conflictBanner).toContainText(/updated in another tab or session/i);
    await expect(cart2.getByText(/2 items/i)).toBeVisible();

    // 6. Verify Tab 2 can now intentionally review and continue (Clear cart succeeds with refreshed version!).
    const retryClearPromise = tab2.waitForResponse(
      (res) => res.url().includes("/api/cart") && res.request().method() === "DELETE",
    );
    await cart2.getByRole("button", { name: "Clear cart" }).click();
    const retryClearResponse = await retryClearPromise;
    expect(retryClearResponse.status()).toBe(200);
    await expect(cart2.getByText(/Your cart is empty/i)).toBeVisible();
    await expect(conflictBanner).toBeHidden();

    // 7. Verify Tab 1 (now holding stale version after Tab 2 cleared) also gets 409 on Remove!
    const staleRemovePromise = tab1.waitForResponse(
      (res) => res.url().includes("/api/cart/items/") && res.request().method() === "DELETE",
    );
    await cart1.getByRole("button", { name: /^Remove / }).first().click();
    const staleRemoveRes = await staleRemovePromise;
    expect(staleRemoveRes.status()).toBe(409);
    await expect(tab1.getByTestId("cart-conflict-banner")).toBeVisible();
    await expect(cart1.getByText(/Your cart is empty/i)).toBeVisible();

    await tab2.close();
  });
});
