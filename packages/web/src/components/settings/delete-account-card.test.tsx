/**
 * R9-284 T9: the delete-account card.
 *
 * 1. Nothing is sent until the user opens the form and types the confirmation the server
 *    expects (their email, or the phrase when there is no real email).
 * 2. A confirmed delete posts only the typed confirmation, then signs out and leaves for the
 *    public goodbye page.
 * 3. A refused delete stays signed in and says so.
 */

import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { DeleteAccountCard } from "./delete-account-card";

const { apiPost, apiGet } = vi.hoisted(() => ({
  apiPost: vi.fn(),
  apiGet: vi.fn(),
}));
const PHRASE = "delete my account";
const signOut = vi.fn();
const replace = vi.fn();
let email: string | null = "Ann@Example.test";

vi.mock("@/lib/api/use-api", () => {
  // R9-361: one client for every render, as the real `useApi` gives.
  const api = { POST: apiPost, GET: apiGet };
  return { useApi: () => api };
});

vi.mock("@/auth", () => ({
  useAccount: () => ({
    name: "",
    email,
    imageUrl: null,
    available: true,
    signOut,
    manageAccount: () => undefined,
  }),
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace }),
}));

/** The server's expected confirmation (review M5), as GET /v1/me/erase answers it. */
function expects(
  confirm: string,
  wallet: { plan_code: string; lots?: number[] } = { plan_code: "free" },
) {
  apiGet.mockImplementation((path: string) =>
    Promise.resolve({
      response: new Response(null, { status: 200 }),
      data:
        path === "/v1/me/wallet"
          ? {
              plan_code: wallet.plan_code,
              payg_lots: (wallet.lots ?? []).map((remaining) => ({
                credits_remaining: remaining,
                credits_total: 1000,
                expires_at: "2027-01-01T00:00:00Z",
              })),
            }
          : { confirm },
    }),
  );
}

function renderCard() {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <DeleteAccountCard />
    </NextIntlClientProvider>,
  );
}

function slot(name: string): HTMLElement {
  return document.querySelector(`[data-slot="${name}"]`) as HTMLElement;
}

async function openAndType(text: string) {
  fireEvent.click(slot("delete-account-start"));
  await waitFor(() => expect(apiGet).toHaveBeenCalledWith("/v1/me/erase"));
  await screen.findByText(/To confirm, type/);
  fireEvent.change(slot("delete-account-confirm"), {
    target: { value: text },
  });
}

afterEach(() => {
  apiPost.mockReset();
  apiGet.mockReset();
  signOut.mockReset();
  replace.mockReset();
  email = "Ann@Example.test";
});

describe("delete account card", () => {
  it("keeps the button off until the confirmation matches", async () => {
    expects("ann@example.test");
    renderCard();
    await openAndType("someone@else.test");

    expect((slot("delete-account-submit") as HTMLButtonElement).disabled).toBe(
      true,
    );
    fireEvent.submit(
      slot("delete-account-submit").closest("form") as HTMLFormElement,
    );
    expect(apiPost).not.toHaveBeenCalled();
  });

  it("posts the confirmation, signs out and leaves for the goodbye page", async () => {
    apiPost.mockResolvedValue({
      response: new Response(null, { status: 202 }),
      data: { erasure_id: "erasure_1", state: "pending" },
    });
    expects("ann@example.test");
    renderCard();
    await openAndType("ann@example.test");

    fireEvent.click(slot("delete-account-submit"));

    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith("/account-deleted"),
    );
    expect(apiPost).toHaveBeenCalledWith("/v1/me/erase", {
      body: { confirm: "ann@example.test" },
    });
    expect(signOut).toHaveBeenCalledOnce();
  });

  it("stays signed in and says so when the server refuses", async () => {
    apiPost.mockResolvedValue({
      response: new Response(null, { status: 422 }),
      error: { error: "account_erase_unconfirmed", detail: "no" },
    });
    expects("ann@example.test");
    renderCard();
    await openAndType("ann@example.test");

    fireEvent.click(slot("delete-account-submit"));

    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(signOut).not.toHaveBeenCalled();
    expect(replace).not.toHaveBeenCalled();
  });

  it("asks for what the server expects, not the provider's email", async () => {
    // Review M5: Clerk says Ann@Example.test, the stored account has no real email.
    expects(PHRASE);
    renderCard();
    await openAndType("ann@example.test");
    expect((slot("delete-account-submit") as HTMLButtonElement).disabled).toBe(
      true,
    );

    fireEvent.change(slot("delete-account-confirm"), {
      target: { value: PHRASE },
    });

    expect((slot("delete-account-submit") as HTMLButtonElement).disabled).toBe(
      false,
    );
  });

  it.each([
    ["a paid plan", { plan_code: "pro" }],
    ["prepaid credits left", { plan_code: "free", lots: [500] }],
  ])("says nothing is refunded for %s", async (_name, wallet) => {
    expects("ann@example.test", wallet);
    renderCard();
    await openAndType("");

    const line = await waitFor(() => {
      const found = slot("delete-account-refund");
      expect(found).not.toBeNull();
      return found;
    });
    expect(line.textContent).toBe(messages.settings.deleteAccountRefund);
    expect(line.textContent).toContain("Your plan ends now");
    expect(line.textContent).toContain("not refunded");
    expect(line.textContent).toContain("contact support before");
  });

  it("does not mention refunds to a free user with no prepaid credits", async () => {
    expects("ann@example.test", { plan_code: "free", lots: [0] });
    renderCard();
    await openAndType("");

    await waitFor(() => expect(apiGet).toHaveBeenCalledWith("/v1/me/wallet"));
    expect(slot("delete-account-refund")).toBeNull();
  });

  it("reads the confirmation and the wallet once per opening", async () => {
    // R9-361: the real `useApi` keeps one client, so the form's re-renders (here a key
    // typed) do not cancel and repeat a read still in flight. Both reads are held open
    // until the user has typed; a mock that built a new client per render would read twice.
    expects("ann@example.test");
    const answer = apiGet.getMockImplementation() as (
      path: string,
    ) => Promise<unknown>;
    const held: Array<() => void> = [];
    apiGet.mockImplementation(
      (path: string) =>
        new Promise((resolve) => {
          held.push(() => resolve(answer(path)));
        }),
    );
    renderCard();
    fireEvent.click(slot("delete-account-start"));
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(2));
    fireEvent.change(slot("delete-account-confirm"), {
      target: { value: "ann@example.test" },
    });
    await act(async () => {
      for (const release of held.splice(0)) release();
    });
    await waitFor(() =>
      expect(
        (slot("delete-account-submit") as HTMLButtonElement).disabled,
      ).toBe(false),
    );
    expect(apiGet.mock.calls.map(([path]) => path).sort()).toEqual([
      "/v1/me/erase",
      "/v1/me/wallet",
    ]);
  });

  it("signs out first, and only then leaves for the goodbye page", async () => {
    // Review L6: the next page must not still hold the session.
    let finishSignOut: () => void = () => undefined;
    signOut.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          finishSignOut = resolve;
        }),
    );
    apiPost.mockResolvedValue({
      response: new Response(null, { status: 202 }),
      data: { erasure_id: "erasure_1", state: "pending" },
    });
    expects("ann@example.test");
    renderCard();
    await openAndType("ann@example.test");

    fireEvent.click(slot("delete-account-submit"));

    await waitFor(() => expect(signOut).toHaveBeenCalledOnce());
    expect(replace).not.toHaveBeenCalled();
    finishSignOut();
    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith("/account-deleted"),
    );
  });

  it("keeps the delete off until the wallet has answered", async () => {
    // Review L-5: the refund line must be settled before anyone can confirm.
    let answerWallet: (value: unknown) => void = () => undefined;
    apiGet.mockImplementation((path: string) =>
      path === "/v1/me/wallet"
        ? new Promise((resolve) => {
            answerWallet = resolve;
          })
        : Promise.resolve({
            response: new Response(null, { status: 200 }),
            data: { confirm: "ann@example.test" },
          }),
    );
    renderCard();
    await openAndType("ann@example.test");

    expect((slot("delete-account-submit") as HTMLButtonElement).disabled).toBe(
      true,
    );
    answerWallet({
      response: new Response(null, { status: 200 }),
      data: { plan_code: "free", payg_lots: [] },
    });

    await waitFor(() =>
      expect(
        (slot("delete-account-submit") as HTMLButtonElement).disabled,
      ).toBe(false),
    );
  });

  it("shows the line and allows the delete when the wallet cannot be read", async () => {
    apiGet.mockImplementation((path: string) =>
      path === "/v1/me/wallet"
        ? Promise.reject(new Error("wallet down"))
        : Promise.resolve({
            response: new Response(null, { status: 200 }),
            data: { confirm: "ann@example.test" },
          }),
    );
    renderCard();
    await openAndType("ann@example.test");

    await waitFor(() => expect(slot("delete-account-refund")).not.toBeNull());
    expect((slot("delete-account-submit") as HTMLButtonElement).disabled).toBe(
      false,
    );
  });

  it("leaves for the goodbye page even when sign-out fails", async () => {
    // Review L-6: the account is gone either way.
    signOut.mockRejectedValue(new Error("clerk is down"));
    apiPost.mockResolvedValue({
      response: new Response(null, { status: 202 }),
      data: { erasure_id: "erasure_1", state: "pending" },
    });
    expects("ann@example.test");
    renderCard();
    await openAndType("ann@example.test");

    fireEvent.click(slot("delete-account-submit"));

    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith("/account-deleted"),
    );
    expect(signOut).toHaveBeenCalledWith({ redirectUrl: "/account-deleted" });
  });

  it("counts a wallet that has not answered in 10 s as unknown", async () => {
    // Round 3 LOW-7: the line shows and the delete is allowed, instead of waiting forever.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      apiGet.mockImplementation((path: string) =>
        path === "/v1/me/wallet"
          ? new Promise(() => undefined) // never answers
          : Promise.resolve({
              response: new Response(null, { status: 200 }),
              data: { confirm: "ann@example.test" },
            }),
      );
      renderCard();
      await openAndType("ann@example.test");
      expect(
        (slot("delete-account-submit") as HTMLButtonElement).disabled,
      ).toBe(true);

      await vi.advanceTimersByTimeAsync(10_000);

      await waitFor(() => expect(slot("delete-account-refund")).not.toBeNull());
      expect(
        (slot("delete-account-submit") as HTMLButtonElement).disabled,
      ).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("leaves for the goodbye page when sign-out has not settled in 10 s", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      signOut.mockImplementation(() => new Promise<void>(() => undefined));
      apiPost.mockResolvedValue({
        response: new Response(null, { status: 202 }),
        data: { erasure_id: "erasure_1", state: "pending" },
      });
      expects("ann@example.test");
      renderCard();
      await openAndType("ann@example.test");

      fireEvent.click(slot("delete-account-submit"));
      await waitFor(() => expect(signOut).toHaveBeenCalledOnce());
      expect(replace).not.toHaveBeenCalled();

      await vi.advanceTimersByTimeAsync(10_000);

      await waitFor(() =>
        expect(replace).toHaveBeenCalledWith("/account-deleted"),
      );
    } finally {
      vi.useRealTimers();
    }
  });
});
