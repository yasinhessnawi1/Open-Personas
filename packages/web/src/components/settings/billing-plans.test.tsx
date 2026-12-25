/**
 * Spec M5 (T3) — plan picker, packs, portal (D-M5-4/5/6).
 *
 * Two things these guard that are easy to get wrong:
 *
 * 1. **Nothing money-shaped is posted.** The client sends a plan/pack CODE and nothing
 *    else; the server derives price, credit amount and Stripe Price id. A client-supplied
 *    price is the one bug in this task that costs real money, so the request bodies are
 *    asserted exactly, not loosely.
 * 2. **No dead affordances.** Free renders as a tier with no button (the backend 400s it),
 *    a failed checkout surfaces honest copy instead of a stuck spinner, and a disabled
 *    billing surface renders nothing at all.
 * 3. **The buyer asks for an immediate start first** (D-OWNER-12-10-b, ruling 7). Every
 *    plan and pack button stays disabled until the box is ticked, the box states the
 *    14-day withdrawal right and the refund rule, and the request travels in the body.
 */

import { act, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { ApiError } from "@/lib/api/client";
import { takeBalanceBeforePayment } from "./balance-before-payment";
import { BillingPlans } from "./billing-plans";

const { apiGet, apiPost } = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
}));

vi.mock("@/lib/api/use-api", () => {
  // R9-361: one client for every render, as the real `useApi` gives.
  const api = { GET: apiGet, POST: apiPost };
  return { useApi: () => api };
});

const CATALOG = {
  enabled: true,
  publishable_key: "pk_test",
  plans: [
    {
      code: "free",
      monthly_price_credits: 0,
      included_allowance_credits: 300,
      auto_topup_eligible: false,
      is_default: true,
    },
    {
      code: "plus",
      monthly_price_credits: 1500,
      included_allowance_credits: 2000,
      auto_topup_eligible: false,
      is_default: false,
    },
    {
      code: "pro",
      monthly_price_credits: 5000,
      included_allowance_credits: 6000,
      auto_topup_eligible: true,
      is_default: false,
    },
  ],
  packs: [
    { code: "5", price_credits: 500, granted_credits: 500, expiry_months: 12 },
    {
      code: "10",
      price_credits: 1000,
      granted_credits: 1000,
      expiry_months: 12,
    },
  ],
  auto_topup_threshold_credits: 200,
  auto_topup_amount_credits: 1000,
};

function ok(data: unknown) {
  return { response: new Response(null, { status: 200 }), data };
}

function setup(
  planCode = "free",
  catalog: typeof CATALOG = CATALOG,
  hasLiveSubscription = planCode !== "free",
) {
  apiGet.mockImplementation((path: string) =>
    Promise.resolve(
      path === "/v1/billing/config"
        ? ok(catalog)
        : ok({
            total_balance: 500,
            allowance_balance: 500,
            plan_code: planCode,
            has_live_subscription: hasLiveSubscription,
          }),
    ),
  );
}

function renderPlans() {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <BillingPlans accountId="user_1" />
    </NextIntlClientProvider>,
  );
}

/** Each plan row's terms line, keyed by plan code. */
function planTermsText(): Record<string, string> {
  return Object.fromEntries(
    Array.from(document.querySelectorAll('[data-slot="plan-row"]')).map(
      (row) => [
        row.getAttribute("data-plan") ?? "",
        row.querySelector('[data-slot="plan-terms"]')?.textContent ?? "",
      ],
    ),
  );
}

function packLabels(): string[] {
  return Array.from(document.querySelectorAll('[data-slot="pack-cta"]')).map(
    (el) => el.textContent ?? "",
  );
}

/** Tick the immediate-start box (the first one; both cards share one answer). */
function tickConsent() {
  (
    document.querySelector(
      '[data-slot="immediate-start-consent"] input',
    ) as HTMLInputElement
  ).click();
}

function purchaseButtons(): HTMLButtonElement[] {
  return Array.from(
    document.querySelectorAll<HTMLButtonElement>(
      '[data-slot="plan-cta"], [data-slot="pack-cta"]',
    ),
  );
}

const assign = vi.fn();

beforeEach(() => {
  Object.defineProperty(window, "location", {
    value: { assign },
    writable: true,
  });
});

afterEach(() => {
  apiGet.mockReset();
  apiPost.mockReset();
  assign.mockReset();
  window.sessionStorage.clear();
});

describe("billing plans", () => {
  it("renders every plan from the catalog", async () => {
    setup();
    renderPlans();
    await waitFor(() =>
      expect(document.querySelectorAll('[data-slot="plan-row"]').length).toBe(
        3,
      ),
    );
  });

  it("reads the catalog and the wallet once per visit, however often it re-renders", async () => {
    // R9-361: the real `useApi` keeps one client, so the load effect runs once. Ticking
    // the box re-renders the card; that is not a new visit and must not read again.
    setup();
    renderPlans();
    await waitFor(() => expect(purchaseButtons().length).toBe(4));
    tickConsent();
    await waitFor(() =>
      expect(purchaseButtons().every((b) => !b.disabled)).toBe(true),
    );
    // Let any effect the last render scheduled run before counting.
    await act(async () => {});
    expect(apiGet.mock.calls.map(([path]) => path).sort()).toEqual([
      "/v1/billing/config",
      "/v1/me/wallet",
    ]);
  });

  it("says what each plan gives in dollars, with the extra over its price", async () => {
    // R9-177 B6 (owner ruling 2026-09-26): one unit, and the extra is computed from the
    // catalog. Exact strings, because a value claim must be exactly right.
    setup();
    renderPlans();
    await waitFor(() =>
      expect(document.querySelectorAll('[data-slot="plan-terms"]').length).toBe(
        3,
      ),
    );
    expect(planTermsText()).toEqual({
      free: "$3 to spend every month, on us.",
      plus: "$20 to spend every month for $15. That's $5 extra.",
      pro: "$60 to spend every month for $50. That's $10 extra.",
    });
  });

  it("drops the extra claim when a plan gives no more than it costs", async () => {
    setup("free", {
      ...CATALOG,
      plans: [
        {
          ...CATALOG.plans[1],
          monthly_price_credits: 1550,
          included_allowance_credits: 1550,
        },
      ],
    });
    renderPlans();
    await waitFor(() =>
      expect(planTermsText().plus).toBe(
        "$15.50 to spend every month for $15.50.",
      ),
    );
  });

  it("labels each pack with the one amount it adds", async () => {
    setup();
    renderPlans();
    await waitFor(() =>
      expect(document.querySelectorAll('[data-slot="pack-cta"]').length).toBe(
        2,
      ),
    );
    expect(packLabels()).toEqual(["Add $5", "Add $10"]);
  });

  it("shows both figures for a pack that grants a different amount", async () => {
    setup("free", {
      ...CATALOG,
      packs: [
        {
          code: "10",
          price_credits: 1000,
          granted_credits: 1250,
          expiry_months: 12,
        },
      ],
    });
    renderPlans();
    await waitFor(() =>
      expect(packLabels()).toEqual(["$10 for $12.50 to spend"]),
    );
  });

  it.each(["free", "plus"])(
    "states that the monthly amount does not carry over (on %s)",
    async (planCode) => {
      // Owner ruling 2026-09-26: one note for every plan, Free included, which has no
      // renewal date to name. The months come from the catalog.
      setup(planCode);
      renderPlans();
      await waitFor(() =>
        expect(
          document.querySelector('[data-slot="plan-renewal-note"]')
            ?.textContent,
        ).toBe(
          "Your monthly amount refreshes each month. What you don't use doesn't carry over; pack credit lasts 12 months.",
        ),
      );
    },
  );

  it("still states the monthly terms when the catalog has no packs", async () => {
    // The note used to vanish with the packs; the plans' own terms do not depend on them.
    setup("free", { ...CATALOG, packs: [] });
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="plan-renewal-note"]')?.textContent,
      ).toBe(
        "Your monthly amount refreshes each month. What you don't use doesn't carry over.",
      ),
    );
  });

  it("gives Free no purchase button", async () => {
    // D-M5-4: the backend 400s a free checkout, so a button would be a dead end.
    setup();
    renderPlans();
    await waitFor(() =>
      expect(document.querySelectorAll('[data-slot="plan-row"]').length).toBe(
        3,
      ),
    );
    expect(
      document.querySelector('[data-slot="plan-cta"][data-plan="free"]'),
    ).toBeNull();
  });

  it("gives the current plan no purchase button", async () => {
    setup("pro");
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-plan="pro"][data-current="true"]'),
      ).not.toBeNull(),
    );
    expect(
      document.querySelector('[data-slot="plan-cta"][data-plan="pro"]'),
    ).toBeNull();
  });

  it.each(["plus", "pro"])(
    "offers a %s subscriber no checkout for another plan (R9-349)",
    async (planCode) => {
      // A subscribe checkout always opens a NEW Stripe subscription, so a button here
      // would bill the subscriber twice. Plan changes go through the portal instead.
      setup(planCode);
      renderPlans();
      await waitFor(() =>
        expect(
          document.querySelector('[data-slot="plan-change-note"]')?.textContent,
        ).toBe(messages.billing.planChangeNote),
      );
      expect(document.querySelectorAll('[data-slot="plan-cta"]').length).toBe(
        0,
      );
      expect(
        document.querySelector('[data-slot="manage-subscription"]'),
      ).not.toBeNull();
      // Packs are one-off top-ups, still on offer to a subscriber and still behind
      // the immediate-start box, which now appears once: beside the packs only.
      expect(purchaseButtons().length).toBe(CATALOG.packs.length);
      expect(
        document.querySelectorAll('[data-slot="immediate-start-consent"]')
          .length,
      ).toBe(1);
      expect(purchaseButtons().every((b) => b.disabled)).toBe(true);
      tickConsent();
      await waitFor(() =>
        expect(purchaseButtons().every((b) => !b.disabled)).toBe(true),
      );
    },
  );

  it("follows the server's live-subscription flag, not the plan code (R9-349)", async () => {
    // Right after a checkout the row holds the subscription while its plan still reads
    // free; the server says it is live, so no second checkout is offered.
    setup("free", CATALOG, true);
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="plan-change-note"]')?.textContent,
      ).toBe(messages.billing.planChangeNote),
    );
    expect(document.querySelectorAll('[data-slot="plan-cta"]').length).toBe(0);
    expect(
      document.querySelector('[data-slot="manage-subscription"]'),
    ).not.toBeNull();
  });

  it("treats a stale paid plan with no live subscription as Free (R9-349)", async () => {
    // A late webhook can leave plus on the row after the subscription ended. The server
    // lets that checkout through, so the page must offer it rather than send the user
    // to a portal with nothing to manage.
    setup("plus", CATALOG, false);
    renderPlans();
    await waitFor(() =>
      expect(
        Array.from(document.querySelectorAll('[data-slot="plan-cta"]')).map(
          (el) => el.getAttribute("data-plan"),
        ),
      ).toEqual(["plus", "pro"]),
    );
    expect(document.querySelector('[data-slot="plan-change-note"]')).toBeNull();
    expect(
      document.querySelector('[data-plan="free"][data-current="true"]'),
    ).not.toBeNull();
    expect(
      document.querySelector('[data-plan="plus"][data-current="true"]'),
    ).toBeNull();
  });

  it("offers a free user every paid plan and no plan-change note", async () => {
    setup("free");
    renderPlans();
    await waitFor(() =>
      expect(document.querySelectorAll('[data-slot="plan-cta"]').length).toBe(
        2,
      ),
    );
    expect(
      Array.from(document.querySelectorAll('[data-slot="plan-cta"]')).map(
        (el) => el.getAttribute("data-plan"),
      ),
    ).toEqual(["plus", "pro"]);
    expect(document.querySelector('[data-slot="plan-change-note"]')).toBeNull();
  });

  it("says plainly when the server refuses a second subscription", async () => {
    // A stale page (the subscription landed after it loaded) can still post a plan
    // checkout; the server answers 409 and nothing is charged.
    setup("free");
    apiPost.mockResolvedValue({
      response: new Response(null, { status: 409 }),
      error: { detail: "you already have a subscription" },
    });
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="plan-cta"][data-plan="pro"]'),
      ).not.toBeNull(),
    );
    tickConsent();
    (
      document.querySelector(
        '[data-slot="plan-cta"][data-plan="pro"]',
      ) as HTMLButtonElement
    ).click();

    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-error"]')?.textContent,
      ).toBe(messages.billing.secondSubscriptionRefused),
    );
    expect(assign).not.toHaveBeenCalled();
  });

  it("keeps the generic copy for any other checkout failure", async () => {
    setup("free");
    apiPost.mockRejectedValue(
      new ApiError(
        400,
        { detail: "not purchasable" },
        {
          limit: null,
          remaining: null,
          reset: null,
          retryAfter: null,
        },
      ),
    );
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="plan-cta"][data-plan="plus"]'),
      ).not.toBeNull(),
    );
    tickConsent();
    (
      document.querySelector(
        '[data-slot="plan-cta"][data-plan="plus"]',
      ) as HTMLButtonElement
    ).click();

    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-error"]')?.textContent,
      ).toBe(messages.billing.checkoutUnavailable),
    );
  });

  it("posts the plan code and the immediate-start request, never a price", async () => {
    setup();
    apiPost.mockResolvedValue(ok({ url: "https://checkout.stripe.test/s" }));
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="plan-cta"][data-plan="plus"]'),
      ).not.toBeNull(),
    );
    tickConsent();
    (
      document.querySelector(
        '[data-slot="plan-cta"][data-plan="plus"]',
      ) as HTMLButtonElement
    ).click();

    await waitFor(() => expect(apiPost).toHaveBeenCalledTimes(1));
    const [path, init] = apiPost.mock.calls[0];
    expect(path).toBe("/v1/billing/checkout");
    // The code and the ticked box, nothing else. Any economics here would be a money bug.
    expect(init.body).toEqual({
      plan_code: "plus",
      immediate_start_consent: true,
    });
  });

  it("posts the pack code and the immediate-start request, never a credit amount", async () => {
    setup();
    apiPost.mockResolvedValue(ok({ url: "https://checkout.stripe.test/p" }));
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="pack-cta"][data-pack="10"]'),
      ).not.toBeNull(),
    );
    tickConsent();
    (
      document.querySelector(
        '[data-slot="pack-cta"][data-pack="10"]',
      ) as HTMLButtonElement
    ).click();

    await waitFor(() => expect(apiPost).toHaveBeenCalledTimes(1));
    const [path, init] = apiPost.mock.calls[0];
    expect(path).toBe("/v1/billing/checkout/pack");
    expect(init.body).toEqual({ pack: "10", immediate_start_consent: true });
  });

  it("redirects to the Stripe url the server returned", async () => {
    setup();
    apiPost.mockResolvedValue(
      ok({ url: "https://checkout.stripe.test/session_x" }),
    );
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="pack-cta"][data-pack="5"]'),
      ).not.toBeNull(),
    );
    tickConsent();
    (
      document.querySelector(
        '[data-slot="pack-cta"][data-pack="5"]',
      ) as HTMLButtonElement
    ).click();
    await waitFor(() =>
      expect(assign).toHaveBeenCalledWith(
        "https://checkout.stripe.test/session_x",
      ),
    );
  });

  it("keeps the balance from before the payment for the return (R9-436)", async () => {
    setup();
    apiPost.mockResolvedValue(ok({ url: "https://checkout.stripe.test/p" }));
    renderPlans();
    await waitFor(() => expect(purchaseButtons().length).toBe(4));
    // Credits were spent since the page opened: what it read then is not "before".
    apiGet.mockResolvedValue(ok({ total_balance: 120 }));
    tickConsent();
    document
      .querySelector<HTMLButtonElement>('[data-slot="pack-cta"]')
      ?.click();
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
    expect(takeBalanceBeforePayment("user_1")).toBe(120);
  });

  it("opens Stripe even when the balance cannot be read (R9-436)", async () => {
    setup();
    apiPost.mockResolvedValue(ok({ url: "https://checkout.stripe.test/p" }));
    renderPlans();
    await waitFor(() => expect(purchaseButtons().length).toBe(4));
    apiGet.mockRejectedValue(new Error("offline"));
    tickConsent();
    document
      .querySelector<HTMLButtonElement>('[data-slot="pack-cta"]')
      ?.click();
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
    expect(takeBalanceBeforePayment("user_1")).toBeNull();
  });

  it("keeps every purchase button disabled until the immediate-start box is ticked", async () => {
    setup();
    renderPlans();
    await waitFor(() => expect(purchaseButtons().length).toBe(4));
    expect(purchaseButtons().every((b) => b.disabled)).toBe(true);

    purchaseButtons()[0].click();
    expect(apiPost).not.toHaveBeenCalled();

    tickConsent();
    await waitFor(() =>
      expect(purchaseButtons().every((b) => !b.disabled)).toBe(true),
    );
  });

  it("shows the request beside both the plans and the packs, as one answer", async () => {
    setup();
    renderPlans();
    await waitFor(() => expect(purchaseButtons().length).toBe(4));
    const boxes = Array.from(
      document.querySelectorAll<HTMLInputElement>(
        '[data-slot="immediate-start-consent"] input',
      ),
    );
    expect(boxes.length).toBe(2);
    expect(boxes.every((b) => b.required && !b.checked)).toBe(true);

    boxes[1].click();
    await waitFor(() => expect(boxes.every((b) => b.checked)).toBe(true));
  });

  it("states the withdrawal right and the refund rule before the box is ticked", async () => {
    // Ruling 7 with the orchestrator's refund ruling: 14 days, unused pack credits back,
    // a plan pro rata by the smaller unused share. Exact copy, because it is a legal term.
    setup();
    renderPlans();
    await waitFor(() => expect(purchaseButtons().length).toBe(4));
    const label = document.querySelector(
      '[data-slot="immediate-start-consent"]',
    )?.textContent;
    expect(label).toBe(messages.billing.immediateStartConsent);
    expect(label).toMatch(/14 days/);
    expect(label).toMatch(/unused credits/);
    expect(label).toMatch(/whichever is smaller/);
  });

  it("never gates manage-subscription behind the box (it buys nothing)", async () => {
    setup("plus");
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="manage-subscription"]'),
      ).not.toBeNull(),
    );
    expect(
      (
        document.querySelector(
          '[data-slot="manage-subscription"]',
        ) as HTMLButtonElement
      ).disabled,
    ).toBe(false);
  });

  it("states the pack expiry term at purchase", async () => {
    // D-M5-13: bought credits really do expire, so the term ships with the offer rather
    // than being discovered after they vanish.
    setup();
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="pack-expiry-note"]'),
      ).not.toBeNull(),
    );
    expect(
      document.querySelector('[data-slot="pack-expiry-note"]')?.textContent,
    ).toMatch(/12 months/);
  });

  it("surfaces an honest error when checkout cannot open", async () => {
    // The backend 400s an unconfigured Price. Never a dead spinner.
    setup();
    apiPost.mockRejectedValue(new Error("400"));
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="pack-cta"][data-pack="5"]'),
      ).not.toBeNull(),
    );
    tickConsent();
    (
      document.querySelector(
        '[data-slot="pack-cta"][data-pack="5"]',
      ) as HTMLButtonElement
    ).click();

    await waitFor(() =>
      expect(
        screen.getByText(messages.billing.checkoutUnavailable),
      ).toBeTruthy(),
    );
    expect(assign).not.toHaveBeenCalled();
    // The spinner cleared: the button is usable again.
    const cta = document.querySelector(
      '[data-slot="pack-cta"][data-pack="5"]',
    ) as HTMLButtonElement;
    expect(cta.disabled).toBe(false);
  });

  it("shows manage-subscription only to a subscriber", async () => {
    setup("plus");
    renderPlans();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="manage-subscription"]'),
      ).not.toBeNull(),
    );
  });

  it("hides manage-subscription from a free user", async () => {
    setup("free");
    renderPlans();
    await waitFor(() =>
      expect(document.querySelectorAll('[data-slot="plan-row"]').length).toBe(
        3,
      ),
    );
    expect(
      document.querySelector('[data-slot="manage-subscription"]'),
    ).toBeNull();
  });

  it("renders nothing at all when billing is disabled", async () => {
    // D-M5-3: community must have no purchase affordance to click.
    apiGet.mockRejectedValue(new Error("404"));
    const { container } = renderPlans();
    await waitFor(() => expect(container.firstChild).toBeNull());
    expect(container.querySelectorAll("button").length).toBe(0);
  });
});
