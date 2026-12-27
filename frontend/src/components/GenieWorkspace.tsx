"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { FormEvent, useCallback, useEffect, useRef, useState } from "react";

import { CartPanel } from "@/components/CartPanel";
import { MenuCards, RestaurantCards } from "@/components/CatalogCards";
import { ConfirmationCard } from "@/components/ConfirmationCard";
import { OrderTrackerPanel } from "@/components/OrderTrackerPanel";
import { ToolTrace } from "@/components/ToolTrace";
import {
  buildClearCartPath,
  buildRemoveCartItemPath,
  buildRemoveIncompatiblePayload,
  executeCartMutationWithConflictRecovery,
  getCartExpectedVersion,
} from "@/lib/cartConcurrency";
import { buildAddDishActionPayload, buildMenuFetchPath } from "@/lib/catalogActions";
import { DisplayTurn, hydrateTurnsFromMessages } from "@/lib/conversationHydration";
import { consumeSSEStream } from "@/lib/sse";
import {
  describeToolResult,
  describeToolStart,
  formatCurrencyInr,
} from "@/lib/toolFormatters";
import {
  ActiveConfirmationState,
  ApiErrorPayload,
  CartState,
  ConfirmationPreviewPayload,
  ConversationMessage,
  ConversationSummary,
  formatApiError,
  MenuDishItem,
  MenuRestaurantInfo,
  OrderRecord,
  PendingAllergenConsentState,
  RestaurantSearchItem,
  ToolTraceEntry,
  UsageSummaryPayload,
  UserProfile,
} from "@/lib/types";

const STARTER_PROMPTS: ReadonlyArray<string> = [
  "Find me something vegetarian under ₹300",
  "Show top-rated open restaurants near me",
  "Check my cart",
];

export function GenieWorkspace() {
  const router = useRouter();

  const [bootstrapping, setBootstrapping] = useState(true);
  const [profile, setProfile] = useState<UserProfile | null>(null);
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [activeConversationId, setActiveConversationId] = useState<string | null>(null);
  const [turns, setTurns] = useState<DisplayTurn[]>([]);
  const [loadingMessages, setLoadingMessages] = useState(false);

  const [cart, setCart] = useState<CartState | null>(null);
  const [cartLoading, setCartLoading] = useState(false);
  const [cartMutating, setCartMutating] = useState(false);
  const [cartError, setCartError] = useState<string | null>(null);
  const [cartConflictNotice, setCartConflictNotice] = useState<string | null>(null);

  const [orders, setOrders] = useState<OrderRecord[]>([]);
  const [selectedOrderId, setSelectedOrderId] = useState<string | null>(null);
  const [ordersLoading, setOrdersLoading] = useState(false);
  const [ordersError, setOrdersError] = useState<string | null>(null);
  const [cancellingOrderId, setCancellingOrderId] = useState<string | null>(null);

  const [composerText, setComposerText] = useState("");
  const [isStreaming, setIsStreaming] = useState(false);
  const [catalogActionBusy, setCatalogActionBusy] = useState(false);
  const [pendingCartReplace, setPendingCartReplace] = useState<{
    dishId: string;
    dishName: string;
  } | null>(null);
  const [pendingAllergenConsent, setPendingAllergenConsent] =
    useState<PendingAllergenConsentState | null>(null);
  const [allergenConsentBusy, setAllergenConsentBusy] = useState(false);
  const [globalError, setGlobalError] = useState<string | null>(null);
  const [liveAnnouncement, setLiveAnnouncement] = useState("");

  // Mobile responsive drawers
  const [mobileLeftOpen, setMobileLeftOpen] = useState(false);
  const [mobileRightOpen, setMobileRightOpen] = useState(false);
  const [rightTab, setRightTab] = useState<"cart" | "orders">("cart");

  const abortControllerRef = useRef<AbortController | null>(null);
  const chatScrollRef = useRef<HTMLDivElement | null>(null);
  const shouldAutoScrollRef = useRef(true);
  const composerInputRef = useRef<HTMLTextAreaElement | null>(null);

  const activeConversation =
    conversations.find((c) => c.id === activeConversationId) || null;
  const activeMaxTotalInr = activeConversation?.active_max_total_inr ?? null;

  const handleUnauthorized = useCallback(() => {
    router.replace("/login");
  }, [router]);

  const scrollToBottomIfPinned = useCallback(() => {
    const el = chatScrollRef.current;
    if (!el || !shouldAutoScrollRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, []);

  const refreshCart = useCallback(
    async (
      convIdOverride?: string | null,
      options?: { clearConflictNotice?: boolean },
    ): Promise<
      { status: "ok"; cart: CartState } | { status: "unauthorized" } | { status: "error" }
    > => {
      setCartLoading(true);
      setCartError(null);
      try {
        const effectiveConvId =
          convIdOverride !== undefined ? convIdOverride : activeConversationId;
        const url = effectiveConvId
          ? `/api/cart?conversation_id=${encodeURIComponent(effectiveConvId)}`
          : "/api/cart";
        const res = await fetch(url, { cache: "no-store" });
        if (res.status === 401) {
          handleUnauthorized();
          return { status: "unauthorized" };
        }
        if (!res.ok) {
          const errData = (await res.json().catch(() => null)) as ApiErrorPayload | null;
          setCartError(formatApiError(errData, "Could not load cart."));
          return { status: "error" };
        }
        const data = (await res.json()) as CartState;
        setCart(data);
        if (options?.clearConflictNotice) {
          setCartConflictNotice(null);
        }
        return { status: "ok", cart: data };
      } catch {
        setCartError("Network error while refreshing cart.");
        return { status: "error" };
      } finally {
        setCartLoading(false);
      }
    },
    [activeConversationId, handleUnauthorized],
  );

  const refreshOrders = useCallback(async (): Promise<OrderRecord[]> => {
    setOrdersLoading(true);
    setOrdersError(null);
    try {
      const res = await fetch("/api/orders", { cache: "no-store" });
      if (res.status === 401) {
        handleUnauthorized();
        return [];
      }
      if (!res.ok) {
        const errData = (await res.json().catch(() => null)) as ApiErrorPayload | null;
        setOrdersError(formatApiError(errData, "Could not load orders."));
        return [];
      }
      const data = (await res.json()) as { orders: OrderRecord[] };
      const list = data.orders || [];
      setOrders(list);
      if (list.length && !selectedOrderId) {
        setSelectedOrderId(list[0].id);
      }
      return list;
    } catch {
      setOrdersError("Network error while refreshing orders.");
      return [];
    } finally {
      setOrdersLoading(false);
    }
  }, [handleUnauthorized, selectedOrderId]);

  const refreshConversations = useCallback(async (): Promise<ConversationSummary[]> => {
    const res = await fetch("/api/conversations", { cache: "no-store" });
    if (res.status === 401) {
      handleUnauthorized();
      return [];
    }
    if (!res.ok) {
      const errData = (await res.json().catch(() => null)) as ApiErrorPayload | null;
      throw new Error(formatApiError(errData, "Failed to load conversations."));
    }
    const data = (await res.json()) as { conversations: ConversationSummary[] };
    const list = data.conversations || [];
    setConversations(list);
    return list;
  }, [handleUnauthorized]);

  const openConversation = useCallback(
    async (conversationId: string, loadedOrders?: OrderRecord[]) => {
      if (abortControllerRef.current) {
        abortControllerRef.current.abort();
        abortControllerRef.current = null;
        setIsStreaming(false);
      }
      setActiveConversationId(conversationId);
      setMobileLeftOpen(false);
      setLoadingMessages(true);
      setGlobalError(null);

      try {
        const res = await fetch(
          `/api/conversations/${encodeURIComponent(conversationId)}/messages`,
          { cache: "no-store" },
        );
        if (res.status === 401) {
          handleUnauthorized();
          return;
        }
        if (!res.ok) {
          const errData = (await res.json().catch(() => null)) as ApiErrorPayload | null;
          setGlobalError(formatApiError(errData, "Unable to open conversation."));
          return;
        }
        const data = (await res.json()) as {
          messages: ConversationMessage[];
          active_confirmation?: ActiveConfirmationState | null;
          pending_allergen_consent?: PendingAllergenConsentState | null;
        };
        setTurns(
          hydrateTurnsFromMessages(data.messages || [], {
            activeConfirmation: data.active_confirmation ?? null,
            orders: loadedOrders ?? orders,
            describeTool: describeToolResult,
          }),
        );
        setPendingAllergenConsent(data.pending_allergen_consent ?? null);
        shouldAutoScrollRef.current = true;
        try {
          window.sessionStorage.setItem("twiggy_active_conversation", conversationId);
        } catch {
          // Ignore storage unavailability
        }
      } catch {
        setGlobalError("Network error while loading conversation history.");
      } finally {
        setLoadingMessages(false);
      }
    },
    [handleUnauthorized, orders],
  );

  const createNewConversation = useCallback(async (): Promise<string | null> => {
    setGlobalError(null);
    try {
      const res = await fetch("/api/conversations", { method: "POST" });
      if (res.status === 401) {
        handleUnauthorized();
        return null;
      }
      if (!res.ok) {
        const errData = (await res.json().catch(() => null)) as ApiErrorPayload | null;
        setGlobalError(formatApiError(errData, "Could not create a new conversation."));
        return null;
      }
      const created = (await res.json()) as ConversationSummary;
      setConversations((prev) => [created, ...prev.filter((c) => c.id !== created.id)]);
      setActiveConversationId(created.id);
      setTurns([]);
      setPendingAllergenConsent(null);
      setMobileLeftOpen(false);
      try {
        window.sessionStorage.setItem("twiggy_active_conversation", created.id);
      } catch {
        // Ignore storage unavailability
      }
      void refreshCart(created.id);
      composerInputRef.current?.focus();
      return created.id;
    } catch {
      setGlobalError("Network error while creating conversation.");
      return null;
    }
  }, [handleUnauthorized, refreshCart]);

  const bootstrapWorkspace = useCallback(async () => {
    setBootstrapping(true);
    setGlobalError(null);
    try {
      const profileRes = await fetch("/api/profile", { cache: "no-store" });
      if (profileRes.status === 401) {
        handleUnauthorized();
        return;
      }
      if (!profileRes.ok) {
        const errData = (await profileRes.json().catch(() => null)) as ApiErrorPayload | null;
        setGlobalError(
          formatApiError(errData, "Unable to load your profile. Please sign in again."),
        );
        return;
      }
      const loadedProfile = (await profileRes.json()) as UserProfile;
      setProfile(loadedProfile);

      const [convList, , loadedOrders] = await Promise.all([
        refreshConversations(),
        refreshCart(null),
        refreshOrders(),
      ]);

      let savedId: string | null = null;
      try {
        savedId = window.sessionStorage.getItem("twiggy_active_conversation");
      } catch {
        savedId = null;
      }
      const match =
        (savedId && convList.find((c) => c.id === savedId)) || convList[0] || null;
      if (match) {
        await openConversation(match.id, loadedOrders);
        void refreshCart(match.id);
      }
    } catch (err) {
      setGlobalError(
        err instanceof Error && err.message
          ? err.message
          : "Unable to connect to Twiggy Genie. Please retry.",
      );
    } finally {
      setBootstrapping(false);
    }
  }, [handleUnauthorized, openConversation, refreshCart, refreshConversations, refreshOrders]);

  useEffect(() => {
    void bootstrapWorkspace();
    return () => {
      abortControllerRef.current?.abort();
    };
    // Run once on workspace mount.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    scrollToBottomIfPinned();
  }, [turns, scrollToBottomIfPinned]);

  const sendMessage = useCallback(
    async (rawText: string) => {
      const message = rawText.trim();
      if (!message || isStreaming) return;

      setGlobalError(null);
      setComposerText("");
      shouldAutoScrollRef.current = true;

      let convId = activeConversationId;
      if (!convId) {
        convId = await createNewConversation();
        if (!convId) return;
      }

      const userTurnId = `user-${Date.now()}`;
      const assistantTurnId = `assistant-${Date.now()}`;
      setTurns((prev) => [
        ...prev,
        { id: userTurnId, role: "user", content: message },
        {
          id: assistantTurnId,
          role: "assistant",
          content: "",
          streaming: true,
          tools: [],
        },
      ]);

      const controller = new AbortController();
      abortControllerRef.current = controller;
      setIsStreaming(true);
      setLiveAnnouncement("Genie is working on your request.");

      const patchAssistant = (updater: (turn: DisplayTurn) => DisplayTurn) => {
        setTurns((prev) =>
          prev.map((turn) => (turn.id === assistantTurnId ? updater(turn) : turn)),
        );
      };

      try {
        const response = await fetch("/api/chat/stream", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Accept: "text/event-stream",
          },
          body: JSON.stringify({ conversation_id: convId, message }),
          signal: controller.signal,
        });

        if (response.status === 401) {
          handleUnauthorized();
          return;
        }

        const headerConvId = response.headers.get("x-conversation-id");
        if (headerConvId && headerConvId !== convId) {
          convId = headerConvId;
          setActiveConversationId(headerConvId);
        }

        if (!response.ok || !response.body) {
          const errPayload = (await response.json().catch(() => null)) as ApiErrorPayload | null;
          const msg = formatApiError(errPayload, "Unable to reach Genie right now.");
          patchAssistant((t) => ({ ...t, streaming: false, error: msg }));
          setLiveAnnouncement(msg);
          return;
        }

        await consumeSSEStream(
          response.body,
          {
            onEvent: (ev) => {
              const data = ev.data;
              switch (ev.event) {
                case "token": {
                  const piece = typeof data.text === "string" ? data.text : "";
                  if (piece) {
                    patchAssistant((t) => ({ ...t, content: `${t.content}${piece}` }));
                  }
                  break;
                }
                case "tool_call": {
                  const callId = String(data.tool_call_id || `call-${Date.now()}`);
                  const toolName = String(data.tool_name || "tool");
                  const args =
                    data.arguments && typeof data.arguments === "object"
                      ? (data.arguments as Record<string, unknown>)
                      : undefined;
                  const entry: ToolTraceEntry = {
                    id: callId,
                    toolName,
                    summary: describeToolStart(toolName, args),
                    status: "running",
                    arguments: args,
                  };
                  patchAssistant((t) => ({
                    ...t,
                    tools: [...(t.tools ?? []), entry],
                  }));
                  break;
                }
                case "tool_result": {
                  const callId = String(data.tool_call_id || "");
                  const toolName = String(data.tool_name || "tool");
                  const isError = Boolean(data.is_error);
                  const errorCode =
                    typeof data.error_code === "string" ? data.error_code : null;
                  const latencyMs =
                    typeof data.latency_ms === "number" ? data.latency_ms : null;
                  const payload =
                    data.payload && typeof data.payload === "object"
                      ? (data.payload as Record<string, unknown>)
                      : undefined;

                  patchAssistant((t) => {
                    const updatedTools = (t.tools ?? []).map((item) =>
                      item.id === callId
                        ? {
                            ...item,
                            status: (isError ? "error" : "success") as "error" | "success",
                            errorCode,
                            latencyMs,
                            summary: describeToolResult(
                              toolName,
                              isError,
                              errorCode,
                              payload,
                            ),
                            payload,
                          }
                        : item,
                    );

                    const nextTurn: DisplayTurn = { ...t, tools: updatedTools };
                    if (!isError && payload) {
                      if (
                        toolName === "search_restaurants" &&
                        Array.isArray(payload.restaurants)
                      ) {
                        nextTurn.restaurants = payload.restaurants as RestaurantSearchItem[];
                      }
                      if (
                        toolName === "get_menu" &&
                        payload.restaurant &&
                        Array.isArray(payload.dishes)
                      ) {
                        nextTurn.menu = {
                          restaurant: payload.restaurant as MenuRestaurantInfo,
                          dishes: payload.dishes as MenuDishItem[],
                        };
                      }
                    }
                    return nextTurn;
                  });

                  if (
                    isError &&
                    (errorCode === "CONFIRMATION_EXPIRED" ||
                      errorCode === "CART_MODIFIED_SINCE_PREVIEW" ||
                      errorCode === "CONFIRMATION_INVALIDATED")
                  ) {
                    setTurns((prev) =>
                      prev.map((t) =>
                        t.confirmation
                          ? {
                              ...t,
                              confirmationStale: true,
                              confirmationStaleReason:
                                "This preview expired or your cart changed. Request a fresh preview.",
                            }
                          : t,
                      ),
                    );
                  }
                  if (toolName === "add_to_cart" && !isError) {
                    void refreshCart();
                  }
                  break;
                }
                case "cart_updated": {
                  if (data.cart && typeof data.cart === "object") {
                    setCart(data.cart as CartState);
                  } else {
                    void refreshCart();
                  }
                  // Mark prior previews stale because cart contents changed
                  setTurns((prev) =>
                    prev.map((t) =>
                      t.confirmation
                        ? {
                            ...t,
                            confirmationStale: true,
                            confirmationStaleReason:
                              "Your cart changed after this preview. Review a new preview to confirm.",
                          }
                        : t,
                    ),
                  );
                  break;
                }
                case "confirmation_required": {
                  const preview = data as unknown as ConfirmationPreviewPayload;
                  // Mark earlier previews stale before attaching the latest active preview
                  setTurns((prev) =>
                    prev.map((t) => {
                      if (t.id === assistantTurnId) {
                        return { ...t, confirmation: preview, confirmationStale: false };
                      }
                      if (t.confirmation) {
                        return { ...t, confirmationStale: true };
                      }
                      return t;
                    }),
                  );
                  setLiveAnnouncement(
                    `Order preview ready for ${formatCurrencyInr(preview.grand_total_inr)}. Explicit confirmation required.`,
                  );
                  break;
                }
                case "order_placed": {
                  const orderObj = data.order as OrderRecord | undefined;
                  if (orderObj && typeof orderObj === "object") {
                    patchAssistant((t) => ({ ...t, placedOrder: orderObj }));
                    setSelectedOrderId(orderObj.id);
                    setRightTab("orders");
                    setLiveAnnouncement(`Order placed for ${formatCurrencyInr(orderObj.grand_total_inr)}.`);
                  }
                  setTurns((prev) =>
                    prev.map((t) =>
                      t.confirmation ? { ...t, confirmationStale: true } : t,
                    ),
                  );
                  void refreshCart();
                  void refreshOrders();
                  break;
                }
                case "allergen_consent_required": {
                  const pendingList = Array.isArray(data.pending_allergens)
                    ? data.pending_allergens.map((item) => String(item))
                    : [];
                  const targetConvId =
                    typeof data.conversation_id === "string"
                      ? data.conversation_id
                      : convId || "";
                  if (pendingList.length > 0 && targetConvId) {
                    setPendingAllergenConsent({
                      status: "PENDING_CONSENT",
                      pending_allergens: pendingList,
                      conversation_id: targetConvId,
                    });
                    setLiveAnnouncement(
                      `Confirm whether to save ${pendingList.join(", ")} allergy to your permanent profile.`,
                    );
                  }
                  break;
                }
                case "usage_summary": {
                  patchAssistant((t) => ({
                    ...t,
                    usageSummary: data as unknown as UsageSummaryPayload,
                  }));
                  break;
                }
                case "error": {
                  const errMsg =
                    typeof data.message === "string"
                      ? data.message
                      : "An error occurred while processing your request.";
                  patchAssistant((t) => ({ ...t, error: errMsg }));
                  setLiveAnnouncement(errMsg);
                  break;
                }
                case "done": {
                  patchAssistant((t) => ({ ...t, streaming: false }));
                  const stopped = typeof data.stopped_reason === "string" ? data.stopped_reason : "";
                  if (
                    stopped === "allergen_consent_accepted" ||
                    stopped === "allergen_consent_declined"
                  ) {
                    setPendingAllergenConsent(null);
                    if (stopped === "allergen_consent_accepted") {
                      setTurns((prev) =>
                        prev.map((t) =>
                          t.confirmation
                            ? {
                                ...t,
                                confirmationStale: true,
                                confirmationStaleReason:
                                  "Your allergy profile was updated. Please request a fresh preview.",
                              }
                            : t,
                        ),
                      );
                    }
                  }
                  break;
                }
                default:
                  break;
              }
            },
            onParseError: () => {
              patchAssistant((t) => ({
                ...t,
                error: "Received a malformed stream event from the server.",
              }));
            },
          },
          controller.signal,
        );

        await Promise.all([refreshConversations(), refreshCart()]);
      } catch (err) {
        if (err instanceof Error && err.name === "AbortError") {
          patchAssistant((t) => ({
            ...t,
            streaming: false,
            content: t.content || "Stopped.",
          }));
        } else {
          const msg = "Connection interrupted while streaming response.";
          patchAssistant((t) => ({ ...t, streaming: false, error: msg }));
          setLiveAnnouncement(msg);
        }
      } finally {
        patchAssistant((t) => ({ ...t, streaming: false }));
        abortControllerRef.current = null;
        setIsStreaming(false);
      }
    },
    [
      activeConversationId,
      createNewConversation,
      handleUnauthorized,
      isStreaming,
      refreshCart,
      refreshConversations,
      refreshOrders,
    ],
  );

  async function handleViewMenu(restaurantId: string) {
    if (catalogActionBusy) return;
    setGlobalError(null);
    setCatalogActionBusy(true);
    try {
      const basePath = buildMenuFetchPath(restaurantId);
      const path = activeConversationId
        ? `${basePath}?conversation_id=${encodeURIComponent(activeConversationId)}`
        : basePath;
      const res = await fetch(path, { cache: "no-store" });
      if (res.status === 401) {
        handleUnauthorized();
        return;
      }
      if (!res.ok) {
        const errData = (await res.json().catch(() => null)) as ApiErrorPayload | null;
        setGlobalError(formatApiError(errData, "Unable to load restaurant menu."));
        return;
      }
      const menuData = (await res.json()) as {
        restaurant: MenuRestaurantInfo;
        dishes: MenuDishItem[];
      };
      setTurns((prev) => [
        ...prev,
        {
          id: `menu-${Date.now()}`,
          role: "assistant",
          content: "",
          menu: { restaurant: menuData.restaurant, dishes: menuData.dishes },
        },
      ]);
      setLiveAnnouncement(`Loaded menu for ${menuData.restaurant.name}.`);
    } catch {
      setGlobalError("Network error while loading restaurant menu.");
    } finally {
      setCatalogActionBusy(false);
    }
  }

  function markConfirmationsStale(reason: string) {
    setTurns((prev) =>
      prev.map((t) =>
        t.confirmation
          ? {
              ...t,
              confirmationStale: true,
              confirmationStaleReason: reason,
            }
          : t,
      ),
    );
  }

  async function handleRemoveCartItem(dishId: string) {
    if (cartMutating) return;
    setCartMutating(true);
    setCartError(null);
    setCartConflictNotice(null);
    try {
      const expectedVersion = getCartExpectedVersion(cart);
      const outcome = await executeCartMutationWithConflictRecovery<CartState>({
        mutate: () =>
          fetch(buildRemoveCartItemPath(dishId, expectedVersion), {
            method: "DELETE",
          }),
        refreshAuthoritativeCart: () => refreshCart(activeConversationId),
      });
      if (outcome.status === "unauthorized") {
        handleUnauthorized();
        return;
      }
      if (outcome.status === "conflict_refreshed") {
        setCart(outcome.cart);
        setRightTab("cart");
        setCartConflictNotice(outcome.message);
        markConfirmationsStale(
          "Your cart was modified in another session. Review the refreshed cart before ordering.",
        );
        setLiveAnnouncement(outcome.message);
        return;
      }
      if (outcome.status === "conflict_refresh_failed") {
        setRightTab("cart");
        setCartConflictNotice(outcome.message);
        setLiveAnnouncement(outcome.message);
        return;
      }
      if (outcome.status === "network_error") {
        setCartError("Network error while removing item from cart.");
        return;
      }
      if (outcome.status === "error") {
        setCartError(
          formatApiError(outcome.payload as ApiErrorPayload | null, "Could not remove item from cart."),
        );
        return;
      }
      setCart(outcome.cart);
      markConfirmationsStale(
        "Your cart changed after this preview. Review a new preview to confirm.",
      );
      setLiveAnnouncement("Removed item from cart.");
    } finally {
      setCartMutating(false);
    }
  }

  async function handleRemoveIncompatibleItems() {
    if (cartMutating) return;
    setCartMutating(true);
    setCartError(null);
    setCartConflictNotice(null);
    try {
      const expectedVersion = getCartExpectedVersion(cart);
      const outcome = await executeCartMutationWithConflictRecovery<CartState>({
        mutate: () =>
          fetch("/api/cart/remove-incompatible", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(
              buildRemoveIncompatiblePayload({
                conversationId: activeConversationId,
                expectedVersion,
              }),
            ),
          }),
        refreshAuthoritativeCart: () => refreshCart(activeConversationId),
      });
      if (outcome.status === "unauthorized") {
        handleUnauthorized();
        return;
      }
      if (outcome.status === "conflict_refreshed") {
        setCart(outcome.cart);
        setRightTab("cart");
        setCartConflictNotice(outcome.message);
        markConfirmationsStale(
          "Your cart was modified in another session. Review the refreshed cart before ordering.",
        );
        setLiveAnnouncement(outcome.message);
        return;
      }
      if (outcome.status === "conflict_refresh_failed") {
        setRightTab("cart");
        setCartConflictNotice(outcome.message);
        setLiveAnnouncement(outcome.message);
        return;
      }
      if (outcome.status === "network_error") {
        setCartError("Network error while removing incompatible items.");
        return;
      }
      if (outcome.status === "error") {
        setCartError(
          formatApiError(
            outcome.payload as ApiErrorPayload | null,
            "Could not clean up incompatible items.",
          ),
        );
        return;
      }
      setCart(outcome.cart);
      markConfirmationsStale(
        "Incompatible items were removed from your cart. Request a fresh preview to confirm.",
      );
      setLiveAnnouncement("Removed incompatible items from your cart.");
    } finally {
      setCartMutating(false);
    }
  }

  async function handleClearCart() {
    if (cartMutating) return;
    setCartMutating(true);
    setCartError(null);
    setCartConflictNotice(null);
    try {
      const expectedVersion = getCartExpectedVersion(cart);
      const outcome = await executeCartMutationWithConflictRecovery<CartState>({
        mutate: () =>
          fetch(buildClearCartPath(expectedVersion), {
            method: "DELETE",
          }),
        refreshAuthoritativeCart: () => refreshCart(activeConversationId),
      });
      if (outcome.status === "unauthorized") {
        handleUnauthorized();
        return;
      }
      if (outcome.status === "conflict_refreshed") {
        setCart(outcome.cart);
        setRightTab("cart");
        setCartConflictNotice(outcome.message);
        markConfirmationsStale(
          "Your cart was modified in another session. Review the refreshed cart before ordering.",
        );
        setLiveAnnouncement(outcome.message);
        return;
      }
      if (outcome.status === "conflict_refresh_failed") {
        setRightTab("cart");
        setCartConflictNotice(outcome.message);
        setLiveAnnouncement(outcome.message);
        return;
      }
      if (outcome.status === "network_error") {
        setCartError("Network error while clearing cart.");
        return;
      }
      if (outcome.status === "error") {
        setCartError(
          formatApiError(outcome.payload as ApiErrorPayload | null, "Could not clear cart."),
        );
        return;
      }
      setCart(outcome.cart);
      markConfirmationsStale("Your cart was cleared. Add items and preview again.");
      setLiveAnnouncement("Cart cleared.");
    } finally {
      setCartMutating(false);
    }
  }

  async function handleAllergenConsentDecision(decision: "accept" | "decline") {
    if (!pendingAllergenConsent || allergenConsentBusy) return;
    setAllergenConsentBusy(true);
    setGlobalError(null);
    try {
      const res = await fetch(
        `/api/conversations/${encodeURIComponent(pendingAllergenConsent.conversation_id)}/allergen-consent`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            decision,
            allergens: pendingAllergenConsent.pending_allergens,
          }),
        },
      );
      if (res.status === 401) {
        handleUnauthorized();
        return;
      }
      if (!res.ok) {
        const errData = (await res.json().catch(() => null)) as ApiErrorPayload | null;
        setGlobalError(
          formatApiError(errData, "Could not save your allergy preference decision."),
        );
        return;
      }
      const data = (await res.json()) as {
        profile_unsupported_allergens: string[];
      };
      setPendingAllergenConsent(null);
      if (decision === "accept") {
        setProfile((prev) =>
          prev
            ? { ...prev, unsupported_allergens: data.profile_unsupported_allergens }
            : prev,
        );
        markConfirmationsStale(
          "Your allergy profile was updated. Request a fresh preview before ordering.",
        );
        void refreshCart(activeConversationId);
        setLiveAnnouncement("Saved allergy to your permanent profile.");
      } else {
        setLiveAnnouncement(
          "Allergy kept for this conversation only; permanent profile unchanged.",
        );
      }
      void refreshConversations();
    } catch {
      setGlobalError("Network error while recording allergy consent.");
    } finally {
      setAllergenConsentBusy(false);
    }
  }

  async function handleAddDish(
    dishId: string,
    dishName: string,
    replaceCart = false,
  ) {
    if (catalogActionBusy) return;
    setGlobalError(null);
    setCartError(null);
    setCartConflictNotice(null);
    setPendingCartReplace(null);
    setCatalogActionBusy(true);
    try {
      // Structured authenticated BFF mutation: never sends untrusted dish names into
      // user-role chat turns, never supplies browser-controlled max_total_inr (F-12),
      // and propagates authoritative Cart.version as expected_version (Wave 4A.1).
      const payload = buildAddDishActionPayload({
        dishId,
        conversationId: activeConversationId,
        quantity: 1,
        replaceCart,
        expectedVersion: getCartExpectedVersion(cart),
      });
      const outcome = await executeCartMutationWithConflictRecovery<CartState>({
        mutate: () =>
          fetch("/api/cart/items", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          }),
        refreshAuthoritativeCart: () => refreshCart(activeConversationId),
      });
      if (outcome.status === "unauthorized") {
        handleUnauthorized();
        return;
      }
      if (outcome.status === "conflict_refreshed") {
        setCart(outcome.cart);
        setRightTab("cart");
        setCartConflictNotice(outcome.message);
        markConfirmationsStale(
          "Your cart was modified in another session. Review the refreshed cart before ordering.",
        );
        setLiveAnnouncement(outcome.message);
        return;
      }
      if (outcome.status === "conflict_refresh_failed") {
        setRightTab("cart");
        setCartConflictNotice(outcome.message);
        setLiveAnnouncement(outcome.message);
        return;
      }
      if (outcome.status === "network_error") {
        setGlobalError("Network error while adding item to cart.");
        return;
      }
      if (outcome.status === "error") {
        if (outcome.code === "DIFFERENT_RESTAURANT_IN_CART" && !replaceCart) {
          setPendingCartReplace({ dishId, dishName });
          setLiveAnnouncement(
            "Your cart has items from another restaurant. Confirm if you want to replace your cart.",
          );
          return;
        }
        setGlobalError(
          formatApiError(outcome.payload as ApiErrorPayload | null, "Could not add item to cart."),
        );
        return;
      }
      setCart(outcome.cart);
      setRightTab("cart");
      // Mark prior order previews stale because cart contents changed.
      markConfirmationsStale(
        "Your cart changed after this preview. Review a new preview to confirm.",
      );
      setLiveAnnouncement(`Added ${dishName} to your cart.`);
    } finally {
      setCatalogActionBusy(false);
    }
  }

  async function handleCancelOrder(orderId: string) {
    setCancellingOrderId(orderId);
    setOrdersError(null);
    try {
      const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/cancel`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "Cancelled by user" }),
      });
      if (res.status === 401) {
        handleUnauthorized();
        return;
      }
      if (!res.ok) {
        const errData = (await res.json().catch(() => null)) as ApiErrorPayload | null;
        setOrdersError(formatApiError(errData, "Order could not be cancelled."));
        return;
      }
      await refreshOrders();
      setLiveAnnouncement("Order cancelled.");
    } catch {
      setOrdersError("Network error while cancelling order.");
    } finally {
      setCancellingOrderId(null);
    }
  }

  async function handleLogout() {
    await fetch("/api/auth/logout", { method: "POST" }).catch(() => {});
    try {
      window.sessionStorage.removeItem("twiggy_active_conversation");
    } catch {
      // Ignore storage unavailability
    }
    router.push("/login");
    router.refresh();
  }

  function handleComposerSubmit(e: FormEvent) {
    e.preventDefault();
    void sendMessage(composerText);
  }

  function handleChatScroll() {
    const el = chatScrollRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    shouldAutoScrollRef.current = distanceFromBottom < 120;
  }

  if (bootstrapping) {
    return (
      <div className="flex min-h-[calc(100vh-57px)] items-center justify-center bg-slate-950 text-sm text-slate-300">
        Loading Twiggy Genie workspace...
      </div>
    );
  }

  const sidebarContent = (
    <div className="flex h-full flex-col">
      <div className="border-b border-slate-800 p-4">
        <div className="flex items-center justify-between gap-2">
          <div>
            <p className="text-sm font-bold text-white">Twiggy Genie</p>
            {profile && (
              <p className="text-[11px] text-slate-400">
                {profile.city} · {profile.diet}
                {profile.allergens.length > 0 ? ` · No ${profile.allergens.join(", ")}` : ""}
              </p>
            )}
          </div>
          <button
            type="button"
            className="rounded-md p-1 text-xs text-slate-400 hover:text-white lg:hidden"
            onClick={() => setMobileLeftOpen(false)}
          >
            Close
          </button>
        </div>

        <button
          type="button"
          onClick={() => void createNewConversation()}
          className="mt-3 w-full rounded-lg bg-amber-400 px-3 py-2 text-xs font-semibold text-slate-950 transition hover:bg-amber-300 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
        >
          + New conversation
        </button>
      </div>

      <nav aria-label="Conversation history" className="flex-1 overflow-y-auto p-3">
        <p className="mb-2 px-2 text-[10px] font-semibold uppercase tracking-wider text-slate-500">
          Conversations
        </p>
        {conversations.length === 0 ? (
          <p className="px-2 text-xs text-slate-500">No conversations yet.</p>
        ) : (
          <ul className="space-y-1">
            {conversations.map((conv) => {
              const isActive = conv.id === activeConversationId;
              const dateLabel = new Date(conv.updated_at).toLocaleString([], {
                month: "short",
                day: "numeric",
                hour: "2-digit",
                minute: "2-digit",
              });
              return (
                <li key={conv.id}>
                  <button
                    type="button"
                    aria-current={isActive ? "page" : undefined}
                    onClick={() => void openConversation(conv.id)}
                    className={`w-full rounded-lg px-3 py-2 text-left text-xs transition focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400 ${
                      isActive
                        ? "border border-amber-500/40 bg-amber-950/30 font-medium text-amber-100"
                        : "border border-transparent text-slate-300 hover:bg-slate-900 hover:text-white"
                    }`}
                  >
                    <p className="truncate">Chat {conv.id.slice(0, 8)}</p>
                    <p className="mt-0.5 flex items-center justify-between text-[10px] text-slate-400">
                      <span>{dateLabel}</span>
                      {conv.active_max_total_inr !== null && (
                        <span className="text-sky-300">
                          ≤ {formatCurrencyInr(conv.active_max_total_inr)}
                        </span>
                      )}
                    </p>
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </nav>

      <div className="space-y-1 border-t border-slate-800 p-3 text-xs">
        <Link
          href="/profile"
          className="block rounded-lg px-3 py-2 text-slate-300 transition hover:bg-slate-900 hover:text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
        >
          Profile &amp; Preferences
        </Link>
        <button
          type="button"
          onClick={() => void handleLogout()}
          className="block w-full rounded-lg px-3 py-2 text-left text-slate-300 transition hover:bg-slate-900 hover:text-red-300 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
        >
          Sign out
        </button>
      </div>
    </div>
  );

  const contextPanelContent = (
    <div className="flex h-full flex-col">
      <div className="flex items-center justify-between border-b border-slate-800 px-3 py-2.5">
        <div role="tablist" aria-label="Cart and orders" className="flex gap-1">
          <button
            type="button"
            role="tab"
            aria-selected={rightTab === "cart"}
            onClick={() => setRightTab("cart")}
            className={`rounded-md px-3 py-1.5 text-xs font-medium transition focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400 ${
              rightTab === "cart"
                ? "bg-slate-800 text-amber-300"
                : "text-slate-400 hover:text-white"
            }`}
          >
            Cart{cart && cart.total_quantity > 0 ? ` (${cart.total_quantity})` : ""}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={rightTab === "orders"}
            onClick={() => setRightTab("orders")}
            className={`rounded-md px-3 py-1.5 text-xs font-medium transition focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400 ${
              rightTab === "orders"
                ? "bg-slate-800 text-amber-300"
                : "text-slate-400 hover:text-white"
            }`}
          >
            Orders{orders.length > 0 ? ` (${orders.length})` : ""}
          </button>
        </div>
        <button
          type="button"
          className="rounded-md p-1 text-xs text-slate-400 hover:text-white xl:hidden"
          onClick={() => setMobileRightOpen(false)}
        >
          Close
        </button>
      </div>

      <div className="flex-1 overflow-y-auto p-4">
        {rightTab === "cart" ? (
          <CartPanel
            cart={cart}
            activeMaxTotalInr={activeMaxTotalInr}
            loading={cartLoading}
            mutating={cartMutating}
            error={cartError}
            conflictNotice={cartConflictNotice}
            onDismissConflict={() => setCartConflictNotice(null)}
            onRefresh={() => void refreshCart(activeConversationId, { clearConflictNotice: true })}
            onRequestPreview={() => {
              setMobileRightOpen(false);
              void sendMessage("Please preview my current order.");
            }}
            onRemoveItem={(dishId) => void handleRemoveCartItem(dishId)}
            onRemoveIncompatible={() => void handleRemoveIncompatibleItems()}
            onClearCart={() => void handleClearCart()}
            previewDisabled={isStreaming}
          />
        ) : (
          <OrderTrackerPanel
            orders={orders}
            selectedOrderId={selectedOrderId}
            loading={ordersLoading}
            cancellingId={cancellingOrderId}
            error={ordersError}
            onSelectOrder={(id) => setSelectedOrderId(id)}
            onRefresh={() => void refreshOrders()}
            onCancelOrder={(id) => void handleCancelOrder(id)}
          />
        )}
      </div>
    </div>
  );

  return (
    <div className="relative flex h-[calc(100vh-57px)] overflow-hidden bg-slate-950 text-slate-100">
      {/* Screen-reader live region for streaming status updates */}
      <div aria-live="polite" aria-atomic="true" className="sr-only">
        {liveAnnouncement}
      </div>

      {/* Desktop Left Sidebar */}
      <aside className="hidden w-64 shrink-0 border-r border-slate-800 bg-slate-950 lg:block">
        {sidebarContent}
      </aside>

      {/* Mobile Left Drawer */}
      {mobileLeftOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Conversations menu"
          className="fixed inset-0 z-40 flex lg:hidden"
        >
          <div className="w-72 border-r border-slate-800 bg-slate-950 shadow-xl">
            {sidebarContent}
          </div>
          <button
            type="button"
            aria-label="Close conversations menu"
            className="flex-1 bg-black/60"
            onClick={() => setMobileLeftOpen(false)}
          />
        </div>
      )}

      {/* Center Conversation Area */}
      <main className="flex min-w-0 flex-1 flex-col">
        {/* Workspace Sub-header (mobile drawer triggers + active cap pill) */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-slate-950/90 px-4 py-2.5">
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setMobileLeftOpen(true)}
              className="rounded-lg border border-slate-700 px-2.5 py-1 text-xs font-medium text-slate-200 hover:border-amber-400 lg:hidden"
            >
              Chats
            </button>
            <h1 className="text-sm font-semibold text-white">
              {activeConversation ? `Genie Chat` : "Start a conversation with Genie"}
            </h1>
            {activeMaxTotalInr !== null && (
              <span className="rounded-full border border-sky-500/40 bg-sky-950/50 px-2.5 py-0.5 text-[11px] font-medium text-sky-200">
                Request limit: {formatCurrencyInr(activeMaxTotalInr)}
              </span>
            )}
          </div>

          <button
            type="button"
            onClick={() => setMobileRightOpen(true)}
            className="rounded-lg border border-slate-700 px-2.5 py-1 text-xs font-medium text-amber-300 hover:border-amber-400 xl:hidden"
          >
            Cart ({cart?.total_quantity ?? 0}) &amp; Orders
          </button>
        </div>

        {globalError && (
          <div
            role="alert"
            className="mx-4 mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-red-500/40 bg-red-950/50 px-4 py-2.5 text-xs text-red-200"
          >
            <span>{globalError}</span>
            <button
              type="button"
              onClick={() => void bootstrapWorkspace()}
              className="rounded-md border border-red-400/50 px-2.5 py-1 text-[11px] font-semibold text-red-100 hover:bg-red-900/60"
            >
              Retry
            </button>
          </div>
        )}

        {pendingAllergenConsent &&
          pendingAllergenConsent.status === "PENDING_CONSENT" &&
          pendingAllergenConsent.pending_allergens.length > 0 && (
            <section
              aria-label="Permanent allergy profile consent"
              role="region"
              className="mx-4 mt-3 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-sky-500/50 bg-sky-950/50 px-4 py-3 text-xs text-sky-100"
            >
              <div className="min-w-0 flex-1">
                <p className="font-semibold text-white">
                  Save{" "}
                  <strong>{pendingAllergenConsent.pending_allergens.join(", ")}</strong>{" "}
                  allergy to your permanent profile?
                </p>
                <p className="mt-0.5 text-[11px] text-sky-200/85">
                  This restriction is already enforced fail-closed in this conversation. Saving it
                  to your profile will protect all future conversations, cart actions, and orders
                  (and invalidate any pending order preview).
                </p>
              </div>
              <div className="flex shrink-0 flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={allergenConsentBusy || isStreaming}
                  onClick={() => void handleAllergenConsentDecision("accept")}
                  className="rounded-md bg-amber-400 px-3 py-1.5 text-[11px] font-semibold text-slate-950 hover:bg-amber-300 disabled:opacity-50"
                >
                  Save to my profile
                </button>
                <button
                  type="button"
                  disabled={allergenConsentBusy || isStreaming}
                  onClick={() => void handleAllergenConsentDecision("decline")}
                  className="rounded-md border border-slate-600 px-3 py-1.5 text-[11px] font-medium text-slate-200 hover:border-slate-400 disabled:opacity-50"
                >
                  Keep for this chat only
                </button>
              </div>
            </section>
          )}

        {pendingCartReplace && (
          <div
            role="alert"
            className="mx-4 mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-950/50 px-4 py-2.5 text-xs text-amber-100"
          >
            <span>
              Your cart already has items from another restaurant. Replace your cart with{" "}
              <strong>{pendingCartReplace.dishName}</strong>?
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={catalogActionBusy}
                onClick={() =>
                  void handleAddDish(
                    pendingCartReplace.dishId,
                    pendingCartReplace.dishName,
                    true,
                  )
                }
                className="rounded-md bg-amber-400 px-2.5 py-1 text-[11px] font-semibold text-slate-950 hover:bg-amber-300 disabled:opacity-50"
              >
                Replace cart
              </button>
              <button
                type="button"
                onClick={() => setPendingCartReplace(null)}
                className="rounded-md border border-slate-600 px-2.5 py-1 text-[11px] text-slate-200 hover:border-slate-400"
              >
                Keep current cart
              </button>
            </div>
          </div>
        )}

        {/* Messages Feed */}
        <div
          ref={chatScrollRef}
          onScroll={handleChatScroll}
          className="flex-1 overflow-y-auto px-4 py-5"
        >
          <div className="mx-auto max-w-3xl space-y-5">
            {loadingMessages ? (
              <p className="py-12 text-center text-sm text-slate-400">
                Loading messages...
              </p>
            ) : turns.length === 0 ? (
              <div className="rounded-2xl border border-slate-800 bg-slate-900/50 p-6 text-center">
                <h2 className="text-lg font-semibold text-white">
                  What are you craving today{profile ? `, ${profile.full_name.split(" ")[0]}` : ""}?
                </h2>
                <p className="mt-1.5 text-xs text-slate-400">
                  Genie checks your dietary profile, allergens, live availability, and budget
                  rules in backend code before anything enters your cart or gets ordered.
                </p>
                <div className="mt-5 flex flex-wrap justify-center gap-2">
                  {STARTER_PROMPTS.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      onClick={() => void sendMessage(prompt)}
                      className="rounded-full border border-slate-700 bg-slate-950 px-3.5 py-1.5 text-xs font-medium text-slate-200 transition hover:border-amber-400 hover:text-amber-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
                    >
                      {prompt}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              turns.map((turn) => (
                <article
                  key={turn.id}
                  className={
                    turn.role === "user"
                      ? "ml-auto max-w-[85%] rounded-2xl rounded-tr-sm bg-amber-400 px-4 py-2.5 text-sm font-medium text-slate-950"
                      : "max-w-[95%] space-y-2 text-sm text-slate-100"
                  }
                >
                  {turn.role === "assistant" && turn.tools && turn.tools.length > 0 && (
                    <ToolTrace entries={turn.tools} isStreaming={turn.streaming} />
                  )}

                  {turn.content ? (
                    <div className="whitespace-pre-wrap leading-relaxed">{turn.content}</div>
                  ) : turn.streaming ? (
                    <p className="animate-pulse text-xs text-slate-400">Genie is thinking...</p>
                  ) : null}

                  {turn.role === "assistant" && turn.restaurants && (
                    <RestaurantCards
                      restaurants={turn.restaurants}
                      disabled={isStreaming || catalogActionBusy}
                      onViewMenu={(rid) => void handleViewMenu(rid)}
                    />
                  )}

                  {turn.role === "assistant" && turn.menu && (
                    <MenuCards
                      restaurant={turn.menu.restaurant}
                      dishes={turn.menu.dishes}
                      disabled={isStreaming || catalogActionBusy}
                      onAddDish={(did, dname) => void handleAddDish(did, dname)}
                    />
                  )}

                  {turn.role === "assistant" && turn.confirmation && (
                    <ConfirmationCard
                      preview={turn.confirmation}
                      isStale={turn.confirmationStale}
                      staleReason={turn.confirmationStaleReason}
                      disabled={isStreaming}
                      onConfirmTurn={(msg) => void sendMessage(msg)}
                      onCancelTurn={() =>
                        void sendMessage("Not now, keep the items in my cart.")
                      }
                    />
                  )}

                  {turn.role === "assistant" && turn.placedOrder && (
                    <section
                      aria-label="Order placed confirmation"
                      className="my-3 rounded-xl border border-emerald-500/50 bg-emerald-950/35 p-4 text-xs"
                    >
                      <p className="text-[11px] font-semibold uppercase tracking-wide text-emerald-300">
                        Order Placed Successfully
                      </p>
                      <p className="mt-1 text-sm font-semibold text-white">
                        {turn.placedOrder.restaurant_name} ·{" "}
                        {formatCurrencyInr(turn.placedOrder.grand_total_inr)}
                      </p>
                      <p className="mt-0.5 text-slate-300">
                        Order #{turn.placedOrder.id.slice(0, 8)} · Status:{" "}
                        {turn.placedOrder.status} · ETA ~{turn.placedOrder.eta_minutes} min
                      </p>
                    </section>
                  )}

                  {turn.error && (
                    <div
                      role="alert"
                      className="rounded-lg border border-red-500/40 bg-red-950/50 px-3 py-2 text-xs text-red-200"
                    >
                      {turn.error}
                    </div>
                  )}
                </article>
              ))
            )}
          </div>
        </div>

        {/* Message Composer */}
        <form
          onSubmit={handleComposerSubmit}
          className="border-t border-slate-800 bg-slate-950 px-4 py-3"
        >
          <div className="mx-auto flex max-w-3xl items-end gap-2">
            <label htmlFor="genie-composer" className="sr-only">
              Message Genie
            </label>
            <textarea
              id="genie-composer"
              ref={composerInputRef}
              rows={1}
              value={composerText}
              disabled={isStreaming}
              placeholder="Ask Genie for dinner ideas, menus, cart updates, or order status..."
              onChange={(e) => setComposerText(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void sendMessage(composerText);
                }
              }}
              className="max-h-36 min-h-[44px] flex-1 resize-y rounded-xl border border-slate-700 bg-slate-900 px-3.5 py-2.5 text-sm text-white placeholder:text-slate-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
            />
            {isStreaming ? (
              <button
                type="button"
                onClick={() => abortControllerRef.current?.abort()}
                className="min-h-[44px] rounded-xl border border-slate-700 bg-slate-900 px-4 text-xs font-semibold text-slate-200 transition hover:border-red-400 hover:text-red-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
              >
                Stop
              </button>
            ) : (
              <button
                type="submit"
                disabled={!composerText.trim()}
                className="min-h-[44px] rounded-xl bg-amber-400 px-5 text-sm font-semibold text-slate-950 transition hover:bg-amber-300 disabled:opacity-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-300"
              >
                Send
              </button>
            )}
          </div>
        </form>
      </main>

      {/* Desktop Right Context Panel */}
      <aside className="hidden w-80 shrink-0 border-l border-slate-800 bg-slate-950 xl:block">
        {contextPanelContent}
      </aside>

      {/* Mobile Right Drawer */}
      {mobileRightOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Cart and orders drawer"
          className="fixed inset-0 z-40 flex justify-end xl:hidden"
        >
          <button
            type="button"
            aria-label="Close cart and orders drawer"
            className="flex-1 bg-black/60"
            onClick={() => setMobileRightOpen(false)}
          />
          <div className="w-80 max-w-[90vw] border-l border-slate-800 bg-slate-950 shadow-xl">
            {contextPanelContent}
          </div>
        </div>
      )}
    </div>
  );
}
