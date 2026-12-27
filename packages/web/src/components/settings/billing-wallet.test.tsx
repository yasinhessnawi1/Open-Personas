/**
 * Spec M5 (T2c) — the wallet on the billing page + the post-checkout re-poll.
 *
 * The load-bearing guarantee is D-M5-2 / R9-050 honesty: on the `?checkout=success`
 * return the grant happens in the WEBHOOK, which may not have landed when Stripe
 * redirects. So the page must never assert a settled balance it has not observed.
 *
 * These tests drive the re-poll through the REAL return path — the component mounted
 * with `awaitingGrant` exactly as the `?checkout=success` page mounts it, on that address
 * and with the balance the purchase button kept — and let the served balance change
 * underneath, rather than hand-invoking a refresh. The transition out of "pending" has to
 * be caused by the same chain production uses.
 */

import { render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { keepBalanceBeforePayment } from "./balance-before-payment";
import { BillingWallet } from "./billing-wallet";

// R9-269: the client must keep ONE identity across renders, as the real `useApi` does
// (it is memoised on Clerk's stable `getToken`). A fresh `{ GET }` per render made
// `load` a new function on every render, so the mount effect ran again after the first
// balance rendered and read the wallet a second time. Whether that second read landed
// before or after the old test took its baseline depended on whether React's passive
// effects or RTL's 0 ms drain ran first, which is why it failed only on busy runners.
const { walletGet, api } = vi.hoisted(() => {
  const get = vi.fn();
  return { walletGet: get, api: { GET: get } };
});

vi.mock("@/lib/api/use-api", () => ({
  useApi: () => api,
}));

/** An openapi-fetch success result, the shape `unwrap` actually consumes. */
function wallet(overrides: Record<string, unknown> = {}) {
  return {
    response: new Response(null, { status: 200 }),
    data: {
      total_balance: 500,
      allowance_balance: 300,
      allowance_period: "2026-08",
      payg_lots: [],
      plan_code: "free",
      auto_topup_enabled: false,
      low_balance: false,
      low_balance_threshold: 60,
      current_period_end: null,
      cancel_at_period_end: false,
      subscription_status: "active",
      ...overrides,
    },
  };
}

function renderWallet(props: Record<string, unknown> = {}) {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <BillingWallet pollIntervalMs={5} accountId="user_1" {...props} />
    </NextIntlClientProvider>,
  );
}

const slot = (name: string) => document.querySelector(`[data-slot="${name}"]`);

/** Back from Stripe, having left with `before` credits (null: none was kept). */
function returnFromStripe(before: number | null, props = {}) {
  window.history.replaceState(null, "", "/settings/billing?checkout=success");
  if (before !== null) keepBalanceBeforePayment("user_1", before);
  return renderWallet({ awaitingGrant: true, ...props });
}

afterEach(() => {
  walletGet.mockReset();
  window.sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

describe("billing wallet", () => {
  it("shows the served balance", async () => {
    walletGet.mockResolvedValue(wallet());
    renderWallet();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-wallet-balance"]')
          ?.textContent,
      ).toBe("$5"),
    );
  });

  it("splits the balance in dollars between the monthly amount and packs", async () => {
    // R9-177 B6: the plans speak dollars, so the balance beside them does too.
    walletGet.mockResolvedValue(
      wallet({ total_balance: 2350, allowance_balance: 1850 }),
    );
    renderWallet();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-wallet-balance"]')
          ?.textContent,
      ).toBe("$23.50"),
    );
    expect(
      screen.getByText(
        "$18.50 from your monthly amount, $5 from credit packs.",
      ),
    ).toBeTruthy();
    expect(screen.getByText(messages.billing.balanceLabel)).toBeTruthy();
  });

  it("reads low_balance from the API rather than recomputing it", async () => {
    // D-M5-11: the per-plan 20% rule lives server-side. A client-side comparison would
    // drift the moment the rule changes, so the flag must be obeyed even when it
    // contradicts what a naive local threshold check would conclude.
    walletGet.mockResolvedValue(
      wallet({
        total_balance: 9999,
        low_balance: true,
        low_balance_threshold: 60,
      }),
    );
    renderWallet();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-wallet-low"]'),
      ).not.toBeNull(),
    );
  });

  it("does not show the low-balance line at a zero balance", async () => {
    // Zero is exhaustion, a different surface (the 402 state), not "running low".
    walletGet.mockResolvedValue(
      wallet({ total_balance: 0, low_balance: true }),
    );
    renderWallet();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-wallet"]'),
      ).not.toBeNull(),
    );
    expect(
      document.querySelector('[data-slot="billing-wallet-low"]'),
    ).toBeNull();
  });

  it("degrades honestly when the wallet cannot be read", async () => {
    walletGet.mockRejectedValue(new Error("boom"));
    renderWallet();
    await waitFor(() =>
      expect(screen.getByText(messages.billing.walletUnavailable)).toBeTruthy(),
    );
  });

  // --- the post-checkout re-poll (D-M5-2) ---

  it("says credits are on the way before the webhook lands", async () => {
    walletGet.mockResolvedValue(wallet({ total_balance: 500 }));
    returnFromStripe(500, { pollIntervalMs: 10_000 });
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-wallet-pending"]'),
      ).not.toBeNull(),
    );
    // The honest part: it reports the balance it actually observed, not an optimistic
    // one that assumes the purchased credits already landed.
    expect(
      document.querySelector('[data-slot="billing-wallet-balance"]')
        ?.textContent,
    ).toBe("$5");
    expect(window.location.search).toBe("?checkout=success");
  });

  it("clears the pending state when the balance actually moves", async () => {
    // The REAL transition: the served balance changes underneath the poll, exactly as it
    // does when the webhook grants the lot. Nothing here hand-invokes a refresh.
    walletGet
      .mockResolvedValueOnce(wallet({ total_balance: 500 }))
      .mockResolvedValue(wallet({ total_balance: 1500 }));
    returnFromStripe(500);

    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-wallet-balance"]')
          ?.textContent,
      ).toBe("$15"),
    );
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-wallet-pending"]'),
      ).toBeNull(),
    );
  });

  it("gives up honestly if the grant never lands", async () => {
    // A webhook that never arrives must not spin forever. The copy stays truthful: the
    // payment did go through, so it says so and asks the user to check back.
    walletGet.mockResolvedValue(wallet({ total_balance: 500 }));
    returnFromStripe(500);
    await waitFor(
      () =>
        expect(
          document.querySelector('[data-slot="billing-wallet-slow"]'),
        ).not.toBeNull(),
      { timeout: 3000 },
    );
    expect(
      document.querySelector('[data-slot="billing-wallet-pending"]'),
    ).toBeNull();
    await waitFor(() => expect(window.location.search).toBe(""));
  });

  it("waits for nothing when the credits are already there (R9-436)", async () => {
    walletGet.mockResolvedValue(wallet({ total_balance: 1500 }));
    // Far slower than one read, also on a busy machine: a poll that starts before the first
    // answer is there would count as a second read.
    returnFromStripe(500, { pollIntervalMs: 200 });
    await waitFor(() =>
      expect(slot("billing-wallet-balance")?.textContent).toBe("$15"),
    );
    await new Promise((r) => setTimeout(r, 450));
    expect(slot("billing-wallet-pending")).toBeNull();
    expect(slot("billing-wallet-slow")).toBeNull();
    expect(walletGet).toHaveBeenCalledTimes(1);
    expect(window.location.search).toBe("");
  });

  it("does not take spent credits for the ones on the way (R9-436)", async () => {
    // A task went on while the buyer was at Stripe, so the first reads are LOWER.
    walletGet
      .mockResolvedValueOnce(wallet({ total_balance: 480 }))
      .mockResolvedValueOnce(wallet({ total_balance: 480 }))
      .mockResolvedValue(wallet({ total_balance: 1480 }));
    returnFromStripe(500);
    await waitFor(() =>
      expect(slot("billing-wallet-balance")?.textContent).toBe("$14.80"),
    );
    expect(slot("billing-wallet-pending")).toBeNull();
    await waitFor(() => expect(window.location.search).toBe(""));
  });

  it("keeps the number fresh, and says nothing, when no balance was kept (R9-436)", async () => {
    walletGet.mockResolvedValue(wallet());
    returnFromStripe(500).unmount(); // this visit took the kept balance
    walletGet.mockReset();
    walletGet
      .mockResolvedValueOnce(wallet({ total_balance: 500 }))
      .mockResolvedValueOnce(wallet({ total_balance: 500 }))
      .mockResolvedValue(wallet({ total_balance: 1500 }));
    returnFromStripe(null);
    await waitFor(() =>
      expect(slot("billing-wallet-balance")?.textContent).toBe("$5"),
    );
    expect(slot("billing-wallet-pending")).toBeNull();
    // So a reload is a normal visit. An effect cleans the address, after the balance shows.
    await waitFor(() => expect(window.location.search).toBe(""));
    await waitFor(() =>
      expect(slot("billing-wallet-balance")?.textContent).toBe("$15"),
    );
    // It stops after the first read and the 15 that follow, and calls nothing slow.
    await waitFor(() => expect(walletGet).toHaveBeenCalledTimes(16));
    await new Promise((r) => setTimeout(r, 60));
    expect(walletGet).toHaveBeenCalledTimes(16);
    expect(slot("billing-wallet-slow")).toBeNull();
  });

  it("does not poll at all on a normal visit", async () => {
    // R9-269: one visit is exactly one read. The count is absolute, not "no more than
    // when the balance first showed", so a second read on mount fails here as surely
    // as a poll that was switched on by mistake (which, at the 5 ms test interval,
    // would read several times in the 60 ms wait).
    walletGet.mockResolvedValue(wallet());
    renderWallet();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-wallet"]'),
      ).not.toBeNull(),
    );
    // Exactly the one load: no poll, and no second fetch from a re-run mount effect.
    await new Promise((r) => setTimeout(r, 60));
    expect(walletGet).toHaveBeenCalledTimes(1);
  });

  it("does not read the wallet again when the page re-renders", async () => {
    // A parent re-render (the billing page updating around it) is not a new visit.
    walletGet.mockResolvedValue(wallet());
    const { rerender } = renderWallet();
    await waitFor(() =>
      expect(
        document.querySelector('[data-slot="billing-wallet"]'),
      ).not.toBeNull(),
    );
    rerender(
      <NextIntlClientProvider locale="en" messages={messages}>
        <BillingWallet pollIntervalMs={5} />
      </NextIntlClientProvider>,
    );
    await new Promise((r) => setTimeout(r, 60));
    expect(walletGet).toHaveBeenCalledTimes(1);
  });
});
