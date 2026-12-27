import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, it } from "node:test";

import {
  buildClearCartPath,
  buildRemoveCartItemPath,
  buildRemoveIncompatiblePayload,
  CART_CONFLICT_REFRESH_FAILED_MESSAGE,
  CART_CONFLICT_REFRESHED_MESSAGE,
  executeCartMutationWithConflictRecovery,
  getCartExpectedVersion,
  isCartVersionConflict,
} from "../src/lib/cartConcurrency.ts";
import { buildAddDishActionPayload } from "../src/lib/catalogActions.ts";

const SRC_DIR = path.resolve(import.meta.dirname, "../src");

describe("Wave 4A.1 Task C — Frontend Cart Optimistic Concurrency & Conflict UX", () => {
  it("propagates authoritative cart.version (including 0) and never invents a version when cart is unloaded", () => {
    assert.equal(getCartExpectedVersion(null), undefined);
    assert.equal(getCartExpectedVersion(undefined), undefined);
    assert.equal(getCartExpectedVersion({}), undefined);
    assert.equal(getCartExpectedVersion({ version: -1 }), undefined);
    assert.equal(getCartExpectedVersion({ version: 1.5 }), undefined);
    assert.equal(getCartExpectedVersion({ version: 0 }), 0);
    assert.equal(getCartExpectedVersion({ version: 4 }), 4);

    // Add payload includes expected_version when loaded, omits when unloaded.
    const withVersion = buildAddDishActionPayload({
      dishId: "D0001",
      quantity: 1,
      expectedVersion: 3,
    });
    assert.deepEqual(withVersion, { dish_id: "D0001", quantity: 1, expected_version: 3 });

    const withZeroVersion = buildAddDishActionPayload({
      dishId: "D0001",
      quantity: 1,
      expectedVersion: 0,
    });
    assert.deepEqual(withZeroVersion, { dish_id: "D0001", quantity: 1, expected_version: 0 });

    const withoutVersion = buildAddDishActionPayload({
      dishId: "D0001",
      quantity: 1,
      expectedVersion: undefined,
    });
    assert.equal("expected_version" in withoutVersion, false);

    // Remove item, clear cart, and remove-incompatible propagate expected_version cleanly.
    assert.equal(buildRemoveCartItemPath("D0001", 5), "/api/cart/items/D0001?expected_version=5");
    assert.equal(buildRemoveCartItemPath("D0001", undefined), "/api/cart/items/D0001");
    assert.equal(buildClearCartPath(5), "/api/cart?expected_version=5");
    assert.equal(buildClearCartPath(0), "/api/cart?expected_version=0");
    assert.equal(buildClearCartPath(undefined), "/api/cart");
    assert.deepEqual(
      buildRemoveIncompatiblePayload({ conversationId: "abc", expectedVersion: 7 }),
      { conversation_id: "abc", expected_version: 7 },
    );
    assert.deepEqual(buildRemoveIncompatiblePayload({ conversationId: "abc" }), {
      conversation_id: "abc",
    });
  });

  it("handles normal version-matched update cleanly without calling refresh", async () => {
    let mutateCalls = 0;
    let refreshCalls = 0;

    const outcome = await executeCartMutationWithConflictRecovery({
      mutate: async () => {
        mutateCalls += 1;
        return {
          status: 200,
          ok: true,
          json: async () => ({ version: 3, items: [{ dish_id: "D0001" }] }),
        };
      },
      refreshAuthoritativeCart: async () => {
        refreshCalls += 1;
        return { status: "ok", cart: { version: 3 } };
      },
    });

    assert.equal(mutateCalls, 1);
    assert.equal(refreshCalls, 0);
    assert.equal(outcome.status, "ok");
    if (outcome.status === "ok") {
      assert.equal(outcome.cart.version, 3);
    }
  });

  it("handles stale 409 CART_VERSION_CONFLICT by refreshing authoritative cart WITHOUT blindly retrying", async () => {
    let mutateCalls = 0;
    let refreshCalls = 0;

    assert.equal(
      isCartVersionConflict(409, { error: { code: "CART_VERSION_CONFLICT" } }),
      true,
    );
    assert.equal(
      isCartVersionConflict(409, { error: { code: "DIFFERENT_RESTAURANT_IN_CART" } }),
      false,
    );

    const outcome = await executeCartMutationWithConflictRecovery({
      mutate: async () => {
        mutateCalls += 1;
        return {
          status: 409,
          ok: false,
          json: async () => ({
            error: {
              code: "CART_VERSION_CONFLICT",
              message: "Cart version mismatch (expected 2, current 3).",
              details: { expected_version: 2, current_version: 3 },
            },
          }),
        };
      },
      refreshAuthoritativeCart: async () => {
        refreshCalls += 1;
        return { status: "ok", cart: { version: 3 } };
      },
    });

    // Must NOT blindly retry the failed mutation!
    assert.equal(mutateCalls, 1);
    assert.equal(refreshCalls, 1);
    assert.equal(outcome.status, "conflict_refreshed");
    if (outcome.status === "conflict_refreshed") {
      assert.equal(outcome.cart.version, 3);
      assert.equal(outcome.message, CART_CONFLICT_REFRESHED_MESSAGE);
    }

    // Subsequent action using refreshed version (3) succeeds cleanly!
    const nextOutcome = await executeCartMutationWithConflictRecovery({
      mutate: async () => ({
        status: 200,
        ok: true,
        json: async () => ({ version: 4 }),
      }),
      refreshAuthoritativeCart: async () => ({ status: "ok", cart: { version: 4 } }),
    });
    assert.equal(nextOutcome.status, "ok");
    if (nextOutcome.status === "ok") {
      assert.equal(nextOutcome.cart.version, 4);
    }
  });

  it("never shows false success when network refresh fails during conflict recovery", async () => {
    let mutateCalls = 0;
    let refreshCalls = 0;

    const outcome = await executeCartMutationWithConflictRecovery({
      mutate: async () => {
        mutateCalls += 1;
        return {
          status: 409,
          ok: false,
          json: async () => ({
            error: { code: "CART_VERSION_CONFLICT", message: "Cart version mismatch." },
          }),
        };
      },
      refreshAuthoritativeCart: async () => {
        refreshCalls += 1;
        return { status: "error" };
      },
    });

    assert.equal(mutateCalls, 1);
    assert.equal(refreshCalls, 1);
    assert.equal(outcome.status, "conflict_refresh_failed");
    if (outcome.status === "conflict_refresh_failed") {
      assert.equal(outcome.message, CART_CONFLICT_REFRESH_FAILED_MESSAGE);
    }
  });

  it("GenieWorkspace and CartPanel propagate expected_version on all cart mutations and render conflict banner", () => {
    const workspaceSrc = fs.readFileSync(
      path.join(SRC_DIR, "components/GenieWorkspace.tsx"),
      "utf-8",
    );
    const cartPanelSrc = fs.readFileSync(
      path.join(SRC_DIR, "components/CartPanel.tsx"),
      "utf-8",
    );

    assert.match(workspaceSrc, /buildRemoveCartItemPath\(dishId, expectedVersion\)/);
    assert.match(workspaceSrc, /buildClearCartPath\(expectedVersion\)/);
    assert.match(workspaceSrc, /buildRemoveIncompatiblePayload\(/);
    assert.match(workspaceSrc, /expectedVersion: getCartExpectedVersion\(cart\)/);
    assert.match(workspaceSrc, /conflictNotice=\{cartConflictNotice\}/);
    assert.match(cartPanelSrc, /data-testid="cart-conflict-banner"/);
  });
});
