/**
 * Spec M5 (T4a) — the auto-top-up toggle (B1).
 *
 * Auto-top-up is the first thing in this product that spends money with no human
 * present, so the guarantees here are about what the browser is allowed to say and send:
 *
 * 1. **Nothing money-shaped is posted.** The body carries the INTENT only. A client that
 *    could name its own top-up amount would be naming its own charge.
 * 2. **The switch shows the STORED state**, not the requested one, so a refused change
 *    snaps back instead of leaving the UI claiming something the engine will not honour.
 * 3. **The numbers come from the API.** The copy states the real threshold and amount
 *    (D-M4-R5) rather than a hardcoded "$2/$10" that would drift the moment the owner
 *    changes them.
 * 4. **Arming asks for an immediate start, once** (D-OWNER-12-10-b, ruling 7). The switch
 *    cannot be turned on until the box is ticked, and the request travels with the
 *    intent. Turning it off stays one click with no box (the anti-dark-pattern rule).
 */

import { render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { AutoTopupCard } from "./auto-topup-card";

const { apiGet, apiPatch } = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPatch: vi.fn(),
}));

vi.mock("@/lib/api/use-api", () => {
  // R9-361: one client for every render, as the real `useApi` gives.
  const api = { GET: apiGet, PATCH: apiPatch };
  return { useApi: () => api };
});

/** An openapi-fetch success result, the shape `unwrap` actually consumes. */
function ok(data: unknown) {
  return { response: new Response(null, { status: 200 }), data };
}

function renderCard(
  overrides: Partial<Parameters<typeof AutoTopupCard>[0]> = {},
) {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <AutoTopupCard
        planCode="pro"
        eligible
        initialEnabled={false}
        thresholdCredits={200}
        amountCredits={1000}
        {...overrides}
      />
    </NextIntlClientProvider>,
  );
}

function theSwitch(): HTMLButtonElement {
  return document.querySelector(
    '[data-slot="auto-topup-switch"]',
  ) as HTMLButtonElement;
}

/** Tick the immediate-start box shown beside a disarmed switch. */
function tickConsent() {
  (
    document.querySelector(
      '[data-slot="auto-topup-consent"] input',
    ) as HTMLInputElement
  ).click();
}

beforeEach(() => {
  // The wallet, read only after a change failed. A test that needs it says what it holds.
  apiGet.mockRejectedValue(new Error("offline"));
});

afterEach(() => {
  apiGet.mockReset();
  apiPatch.mockReset();
});

describe("auto top-up toggle", () => {
  it("posts the intent and the immediate-start request, never an amount", async () => {
    apiPatch.mockResolvedValue(
      ok({ enabled: true, threshold_credits: 200, amount_credits: 1000 }),
    );
    renderCard();
    tickConsent();
    await waitFor(() => expect(theSwitch().disabled).toBe(false));
    theSwitch().click();

    await waitFor(() => expect(apiPatch).toHaveBeenCalledTimes(1));
    const [path, init] = apiPatch.mock.calls[0];
    expect(path).toBe("/v1/me/billing/auto-topup");
    // The intent and the ticked box. Any economics in this body would be a money bug.
    expect(init.body).toEqual({ enabled: true, immediate_start_consent: true });
  });

  it("cannot be armed until the immediate-start box is ticked", async () => {
    renderCard();
    expect(theSwitch().disabled).toBe(true);
    theSwitch().click();
    expect(apiPatch).not.toHaveBeenCalled();
    const box = document.querySelector('[data-slot="auto-topup-consent"]');
    expect(box?.textContent).toBe(messages.billing.autoTopupConsent);
    expect(box?.textContent).toMatch(/14 days/);
  });

  it("turns off in one click, with no box to tick", async () => {
    apiPatch.mockResolvedValue(
      ok({ enabled: false, threshold_credits: 200, amount_credits: 1000 }),
    );
    renderCard({ initialEnabled: true });
    expect(
      document.querySelector('[data-slot="auto-topup-consent"]'),
    ).toBeNull();
    theSwitch().click();

    await waitFor(() => expect(apiPatch).toHaveBeenCalledTimes(1));
    expect(apiPatch.mock.calls[0][1].body).toEqual({
      enabled: false,
      immediate_start_consent: false,
    });
  });

  it("arms the switch when the server confirms", async () => {
    apiPatch.mockResolvedValue(
      ok({ enabled: true, threshold_credits: 200, amount_credits: 1000 }),
    );
    renderCard();
    tickConsent();
    await waitFor(() => expect(theSwitch().disabled).toBe(false));
    theSwitch().click();
    await waitFor(() =>
      expect(theSwitch().getAttribute("aria-checked")).toBe("true"),
    );
  });

  it("shows the STORED state, not the requested one", async () => {
    // The server is the authority: if it refuses or clamps, the switch must show what is
    // actually armed rather than what the click asked for.
    apiPatch.mockResolvedValue(
      ok({ enabled: false, threshold_credits: 200, amount_credits: 1000 }),
    );
    renderCard();
    tickConsent();
    await waitFor(() => expect(theSwitch().disabled).toBe(false));
    theSwitch().click();
    await waitFor(() => expect(apiPatch).toHaveBeenCalledTimes(1));
    expect(theSwitch().getAttribute("aria-checked")).toBe("false");
  });

  it("snaps back and says nothing was charged when the change fails", async () => {
    apiPatch.mockRejectedValue(new Error("409"));
    renderCard({ initialEnabled: true });
    theSwitch().click();

    await waitFor(() =>
      expect(screen.getByText(messages.billing.autoTopupFailed)).toBeTruthy(),
    );
    // Reverted to the last state the server confirmed, not left mid-flight.
    expect(theSwitch().getAttribute("aria-checked")).toBe("true");
  });

  it("stays on when switching it off again fails in the same visit (R9-436)", async () => {
    apiPatch
      .mockResolvedValueOnce(
        ok({ enabled: true, threshold_credits: 200, amount_credits: 1000 }),
      )
      .mockRejectedValue(new Error("offline"));
    renderCard();
    tickConsent();
    await waitFor(() => expect(theSwitch().disabled).toBe(false));
    theSwitch().click();
    await waitFor(() =>
      expect(theSwitch().getAttribute("aria-checked")).toBe("true"),
    );

    theSwitch().click();
    await waitFor(() =>
      expect(screen.getByText(messages.billing.autoTopupFailed)).toBeTruthy(),
    );
    expect(theSwitch().getAttribute("aria-checked")).toBe("true");
  });

  it("shows a change that was stored although its answer got lost (R9-436)", async () => {
    apiPatch.mockRejectedValue(new TypeError("Failed to fetch"));
    apiGet.mockResolvedValue(ok({ auto_topup_enabled: false }));
    renderCard({ initialEnabled: true });
    theSwitch().click();
    await waitFor(() =>
      expect(theSwitch().getAttribute("aria-checked")).toBe("false"),
    );
    expect(apiGet).toHaveBeenCalledWith("/v1/me/wallet");
    expect(screen.queryByText(messages.billing.autoTopupFailed)).toBeNull();
  });

  it("asks for an immediate start again after a lost answer too (R9-436)", async () => {
    apiPatch.mockRejectedValue(new TypeError("Failed to fetch"));
    apiGet
      .mockResolvedValueOnce(ok({ auto_topup_enabled: true }))
      .mockResolvedValueOnce(ok({ auto_topup_enabled: false }));
    renderCard();
    tickConsent();
    await waitFor(() => expect(theSwitch().disabled).toBe(false));
    theSwitch().click();
    await waitFor(() =>
      expect(theSwitch().getAttribute("aria-checked")).toBe("true"),
    );
    theSwitch().click();
    await waitFor(() =>
      expect(theSwitch().getAttribute("aria-checked")).toBe("false"),
    );
    expect(theSwitch().disabled).toBe(true);
  });

  it("states the real threshold and amount from the API", async () => {
    // D-M5-8: the UI says what it actually armed. Hardcoded "$2/$10" copy would drift
    // silently the moment the owner changes the constants.
    renderCard({ thresholdCredits: 500, amountCredits: 2500 });
    expect(screen.getByText(/\$5/)).toBeTruthy();
    expect(screen.getByText(/\$25/)).toBeTruthy();
  });

  it("offers no switch on a plan that does not have it", async () => {
    // D-M5-28: eligibility is the catalog's answer. No dead control that 409s.
    renderCard({ eligible: false, planCode: "free" });
    expect(theSwitch()).toBeNull();
    expect(
      document.querySelector('[data-slot="auto-topup-unavailable"]'),
    ).not.toBeNull();
    expect(screen.getByText(messages.billing.autoTopupProOnly)).toBeTruthy();
  });

  it("does not call the API when the plan is ineligible", async () => {
    renderCard({ eligible: false, planCode: "free" });
    expect(apiPatch).not.toHaveBeenCalled();
  });

  it("reflects an already-armed toggle at load", async () => {
    renderCard({ initialEnabled: true });
    expect(theSwitch().getAttribute("aria-checked")).toBe("true");
  });

  it("disables the switch while a change is in flight", async () => {
    // Prevents a double-click firing two charges' worth of intent at the engine.
    let resolve: (v: unknown) => void = () => {};
    apiPatch.mockReturnValue(
      new Promise((r) => {
        resolve = r;
      }),
    );
    renderCard();
    tickConsent();
    await waitFor(() => expect(theSwitch().disabled).toBe(false));
    theSwitch().click();

    await waitFor(() => expect(theSwitch().disabled).toBe(true));
    resolve(
      ok({ enabled: true, threshold_credits: 200, amount_credits: 1000 }),
    );
    await waitFor(() => expect(theSwitch().disabled).toBe(false));
  });
});
