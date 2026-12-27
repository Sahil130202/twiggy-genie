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

test.describe("Twiggy Genie — Wall-Clock Preview Expiry & Single-Use Replay E2E (A-11)", () => {
  test("3. Real wall-clock preview TTL expiration on reload & single-use confirmation replay rejection", async ({
    page,
  }) => {
    const email = uniqueEmail("e2e_expiry_replay");
    const password = "StrongE2EPassword123!";

    // Register a fresh veg user in isolated twiggy_genie_e2e DB.
    await page.goto("/register");
    await page.locator("#reg-name").fill("Neha Expiry");
    await page.locator("#reg-email").fill(email);
    await page.locator("#reg-password").fill(password);
    await page.locator("#reg-city").selectOption("Bengaluru");
    await page.locator("#reg-diet-veg").check();
    await page.getByRole("button", { name: /create account/i }).click();
    await expect(page).toHaveURL(/\/genie$/);

    // Runtime check: zero auth tokens in localStorage or sessionStorage.
    const storageCheck = await page.evaluate(() => ({
      ls: JSON.stringify(window.localStorage),
      ss: JSON.stringify(window.sessionStorage),
    }));
    expect(storageCheck.ls).not.toContain("eyJ");
    expect(storageCheck.ss).not.toContain("eyJ");

    // Add a safe veg dish via Genie -> real MCP tool -> cart updated.
    await sendChat(page, "Add dish D0001");
    await expect(page.getByRole("region", { name: "Live cart" })).toContainText("1×");

    // 1. Create a real short-TTL (3s) preview via Genie.
    await sendChat(page, "Preview my order");
    const previewCard = page
      .getByRole("region", { name: "Order preview and confirmation" })
      .last();
    await expect(previewCard).toBeVisible();
    await expect(previewCard).toContainText("Order Preview");
    await expect(
      previewCard.getByRole("button", { name: "Confirm Order", exact: true }),
    ).toBeEnabled();

    // 2. Wait 3.5 real wall-clock seconds so PostgreSQL expires_at <= clock_timestamp()!
    await page.waitForTimeout(3500);
    await page.reload();

    const expiredCard = page
      .getByRole("region", { name: "Order preview and confirmation" })
      .last();
    await expect(expiredCard).toBeVisible();
    await expect(expiredCard).toContainText(/Preview expired/i);
    await expect(
      expiredCard.getByRole("button", { name: "Preview expired", exact: true }),
    ).toBeDisabled();

    // Even attempting a chat confirmation turn against the expired preview MUST NOT place an order.
    await sendChat(page, "Yes, I confirm and want to place the order.");
    await expect(page.getByRole("region", { name: "Order placed confirmation" })).toHaveCount(0);
    const ordersAfterExpired = await page.evaluate(async () => {
      const res = await fetch("/api/orders");
      return res.json();
    });
    expect(ordersAfterExpired.orders.length).toBe(0);

    // 3. Create a fresh preview and confirm immediately -> places strictly 1 order.
    await sendChat(page, "Preview my order");
    const freshCard = page
      .getByRole("region", { name: "Order preview and confirmation" })
      .last();
    await expect(freshCard).toContainText("Order Preview");
    await freshCard.getByRole("button", { name: "Confirm Order", exact: true }).click();

    const receipt = page.getByRole("region", { name: "Order placed confirmation" }).last();
    await expect(receipt).toBeVisible();
    await expect(receipt).toContainText("Order Placed Successfully");

    const ordersAfterPlace = await page.evaluate(async () => {
      const res = await fetch("/api/orders");
      return res.json();
    });
    expect(ordersAfterPlace.orders.length).toBe(1);
    const consumedConfirmationId: string = ordersAfterPlace.orders[0].confirmation_id;
    expect(consumedConfirmationId).toBeTruthy();

    // 4. Browser-level single-use confirmation replay: re-sending explicit confirmation with the
    //    consumed confirmation_id MUST NOT create a second order!
    await sendChat(
      page,
      `Yes, I confirm and want to place the order ${consumedConfirmationId}`,
    );
    await expect(page.locator("#genie-composer")).toBeEnabled();

    const ordersAfterReplay = await page.evaluate(async () => {
      const res = await fetch("/api/orders");
      return res.json();
    });
    expect(ordersAfterReplay.orders.length).toBe(1);
  });
});
