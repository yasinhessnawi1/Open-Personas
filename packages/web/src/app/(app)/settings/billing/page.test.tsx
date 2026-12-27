/**
 * Spec M5 (T1) — the billing route + capability gate.
 *
 * The load-bearing assertions: the page RENDERS for the Stripe return URLs prod
 * already points at (the live 404 this task closes); the capability gate shows no
 * purchase affordances when `/v1/billing/config` 404s (community / flag-off,
 * D-M5-3); and the `?checkout=success` landing never claims credits were added,
 * because the webhook may not have landed yet (D-M5-2 / the R9-050 honest-loading
 * rule).
 */

import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import BillingPage from "./page";

const configGet = vi.fn();
const purchasesGet = vi.fn();
const { walletCard, plansCard } = vi.hoisted(() => ({
  walletCard: vi.fn((_props: unknown) => null),
  plansCard: vi.fn((_props: unknown) => null),
}));

vi.mock("@/auth/server", () => ({ auth: async () => ({ userId: "user_1" }) }));

vi.mock("@/lib/api/server", () => ({
  serverApi: () =>
    Promise.resolve({
      // T2c added a second server-side read (`/v1/me/wallet`). This suite is about the
      // ROUTE + capability gate, so only the config probe is driven here; the wallet
      // resolves empty and its own behaviour is covered by billing-wallet.test.tsx /
      // subscription-status-card.test.tsx.
      GET: (path: string) =>
        path === "/v1/billing/config"
          ? configGet(path)
          : path === "/v1/billing/purchases"
            ? purchasesGet()
            : Promise.resolve({ data: null }),
    }),
}));

// The billing page composes client components that call `useApi()` → Clerk's `useAuth`,
// which throws outside a <ClerkProvider>. Stubbed here so this suite stays a test of the
// page's own composition + capability gate; each is exercised in its own file and, more
// to the point, in a real browser (the T2c/T3 community + cloud passes).
//
// NB: the disabled-path tests below (which assert ZERO buttons) still render the REAL
// page, because neither child is mounted when billing is off — so the capability gate is
// not hollowed out by these stubs.
vi.mock("@/components/settings/billing-wallet", () => ({
  BillingWallet: walletCard,
}));
vi.mock("@/components/settings/billing-plans", () => ({
  BillingPlans: plansCard,
}));

vi.mock("@/components/settings/withdrawal-card", () => ({
  WithdrawalCard: (props: { initial: unknown[] | null }) => (
    <div data-testid="withdrawals">{String(props.initial?.length)}</div>
  ),
}));

vi.mock("next-intl/server", () => ({
  getTranslations: (ns: string) => {
    const table = messages[ns as keyof typeof messages] as Record<
      string,
      string
    >;
    return Promise.resolve((key: string) => table[key] ?? `${ns}.${key}`);
  },
}));

/** Renders the async Server Component by awaiting its element. */
async function renderPage(checkout?: string) {
  const ui = await BillingPage({
    searchParams: Promise.resolve(checkout ? { checkout } : {}),
  });
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      {ui}
    </NextIntlClientProvider>,
  );
}

/** Billing enabled (cloud + flag + key). */
function billingEnabled() {
  configGet.mockResolvedValue({ data: { enabled: true } });
}

/** The community / flag-off answer: the whole `/v1/billing` surface 404s. */
function billingDisabled() {
  configGet.mockRejectedValue(
    Object.assign(new Error("API 404 (not_found)"), { status: 404 }),
  );
}

describe("billing route", () => {
  it("renders the billing page instead of a 404", async () => {
    billingEnabled();
    await renderPage();
    expect(screen.getByText(messages.billing.title)).toBeTruthy();
  });

  it("renders the Stripe success return URL prod already points at", async () => {
    billingEnabled();
    await renderPage("success");
    expect(
      document.querySelector('[data-slot="checkout-success"]'),
    ).not.toBeNull();
  });

  it("gives the wallet and the purchase buttons one account (R9-436)", async () => {
    // The buttons keep the balance from before a payment under it, the wallet takes it.
    billingEnabled();
    await renderPage("success");
    expect(walletCard.mock.lastCall?.[0]).toEqual({
      awaitingGrant: true,
      accountId: "user_1",
    });
    expect(plansCard.mock.lastCall?.[0]).toEqual({ accountId: "user_1" });
  });

  it("renders the Stripe cancel return URL", async () => {
    billingEnabled();
    await renderPage("cancel");
    expect(
      document.querySelector('[data-slot="checkout-cancel"]'),
    ).not.toBeNull();
  });

  it("does not claim credits were added before the webhook lands", async () => {
    billingEnabled();
    await renderPage("success");
    const body = messages.billing.successBody.toLowerCase();
    // Honest: confirms the PAYMENT, promises the balance follows. It must never
    // assert a settled balance or render a fabricated number (D-M5-2).
    expect(body).not.toMatch(/credits added|added to your balance/);
    expect(screen.getByText(messages.billing.successTitle)).toBeTruthy();
    expect(/\d/.test(messages.billing.successBody)).toBe(false);
  });

  it("shows no checkout landing card on a plain visit", async () => {
    billingEnabled();
    await renderPage();
    expect(document.querySelector('[data-slot="checkout-success"]')).toBeNull();
    expect(document.querySelector('[data-slot="checkout-cancel"]')).toBeNull();
  });

  it("offers withdrawals only where the api says they exist (R9-456)", async () => {
    billingEnabled();
    await renderPage();
    expect(purchasesGet).not.toHaveBeenCalled();
    expect(screen.queryByTestId("withdrawals")).toBeNull();

    configGet.mockResolvedValue({
      data: { enabled: true, withdrawals_enabled: true },
    });
    purchasesGet.mockResolvedValueOnce({ data: { purchases: [{}, {}] } });
    const { unmount } = await renderPage();
    expect(screen.getByTestId("withdrawals")).toHaveTextContent("2");
    unmount();

    // Purchases that could not be read are not "no purchases".
    purchasesGet.mockRejectedValueOnce(new Error("offline"));
    await renderPage();
    expect(screen.getByTestId("withdrawals")).toHaveTextContent("undefined");
  });

  it("degrades to the unmetered state when billing is disabled", async () => {
    billingDisabled();
    await renderPage();
    expect(screen.getByText(messages.billing.unmeteredBody)).toBeTruthy();
    expect(screen.queryByText(messages.billing.enabledIntro)).toBeNull();
  });

  it("offers no purchase affordance when billing is disabled", async () => {
    billingDisabled();
    const { container } = await renderPage();
    // The capability gate's whole point: no dead buttons, no "upgrade" that 404s.
    expect(container.querySelectorAll("button").length).toBe(0);
  });
});
