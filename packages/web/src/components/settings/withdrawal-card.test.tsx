/**
 * Withdrawing from a purchase on the Billing page (R9-456).
 *
 * Nothing is sent before the second step is confirmed, and what the row says afterwards is
 * what the server stored: after an answer, and after an answer that got lost.
 */

import { act, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { components } from "@/lib/api/schema";
import { WithdrawalCard } from "./withdrawal-card";

type Purchase = components["schemas"]["PurchaseOut"];

const { apiGet, apiPost, refresh } = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  refresh: vi.fn(),
}));

vi.mock("@/lib/api/use-api", () => {
  const api = { GET: apiGet, POST: apiPost };
  return { useApi: () => api };
});
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }) }));

const copy = messages.billing;

const PACK: Purchase = {
  id: "lot_1",
  kind: "pack",
  product: "10",
  purchased_at: "2026-12-20T22:30:00Z",
  withdraw_until: "2027-01-04T00:00:00Z",
  price_credits: 1000,
  refund_cents: 712,
  requested_at: null,
  refunded_at: null,
};
const PLAN: Purchase = {
  ...PACK,
  id: "tx_1",
  kind: "plan",
  product: "plus",
  price_credits: 1500,
  refund_cents: 750,
};
const DONE: Purchase = {
  ...PACK,
  refund_cents: 700,
  requested_at: "2026-12-27T10:00:00Z",
};

const ok = (data: unknown) => ({
  response: new Response(null, { status: 200 }),
  data,
});

const show = (initial: Purchase[] | null) =>
  render(
    <NextIntlClientProvider
      locale="en"
      timeZone="America/Los_Angeles"
      messages={messages}
    >
      <WithdrawalCard initial={initial} />
    </NextIntlClientProvider>,
  );
const press = (name: string) =>
  act(async () => screen.getAllByRole("button", { name })[0].click());

beforeEach(() => {
  apiGet.mockReset().mockRejectedValue(new Error("offline"));
  apiPost.mockReset();
  refresh.mockReset();
});

describe("what the card says", () => {
  it("names each purchase, its last day and what is refunded now", () => {
    show([PACK, PLAN]);

    expect(screen.getByText("Credit pack of $10")).toBeInTheDocument();
    expect(screen.getByText("Plus plan")).toBeInTheDocument();
    expect(
      screen.getByText(/until January 3, 2027 \(UTC\)\. .*\$7\.12/),
    ).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: copy.withdrawStart }),
    ).toHaveLength(2);
  });

  it("is not there without a purchase, and says so when they could not be read", () => {
    const { container, unmount } = show([]);
    expect(container).toBeEmptyDOMElement();
    unmount();

    show(null);
    expect(screen.getByText(copy.withdrawUnavailable)).toBeInTheDocument();
  });

  it("shows a stored withdrawal without a button, and its refund once made", () => {
    const { unmount } = show([DONE]);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText(/We refund \$7 with/)).toBeInTheDocument();
    unmount();

    show([{ ...DONE, refunded_at: "2026-12-29T10:00:00Z" }]);
    expect(
      screen.getByText("We refunded $7 on December 29, 2026."),
    ).toBeInTheDocument();
  });

  it("does not promise a refund of nothing", () => {
    show([{ ...DONE, refund_cents: 0 }]);
    expect(screen.getByText(copy.withdrawNothing)).toBeInTheDocument();
  });

  it("does not promise a refund of nothing in the second step either", async () => {
    show([{ ...PACK, refund_cents: 0 }]);
    await press(copy.withdrawStart);
    expect(screen.getByText(copy.withdrawAskNothing)).toBeInTheDocument();
    expect(screen.queryByText(copy.withdrawAskPack)).toBeNull();
  });
});

describe("withdrawing", () => {
  it("sends nothing before it is confirmed, and can be left", async () => {
    show([PLAN]);
    await press(copy.withdrawStart);
    expect(screen.getByText(copy.withdrawAskPlan)).toBeInTheDocument();
    expect(screen.getByText(/You get \$7\.50 back/)).toBeInTheDocument();

    await press(copy.withdrawKeep);

    expect(
      screen.getByRole("button", { name: copy.withdrawStart }),
    ).toBeInTheDocument();
    expect(apiPost).not.toHaveBeenCalled();
  });

  it("shows what the server stored, also when that is less", async () => {
    apiPost.mockResolvedValue(ok({ purchase: DONE, emailed: true }));
    show([PACK, PLAN]);
    await press(copy.withdrawStart);
    await press(copy.withdrawConfirm);

    expect(apiPost).toHaveBeenCalledExactlyOnceWith(
      "/v1/billing/purchases/{purchase_id}/withdraw",
      { params: { path: { purchase_id: "lot_1" } } },
    );
    expect(await screen.findByText(/We refund \$7 with/)).toBeInTheDocument();
    expect(screen.getByText(copy.withdrawEmailed)).toBeInTheDocument();
    expect(refresh).toHaveBeenCalled();
    expect(
      screen.getAllByRole("button", { name: copy.withdrawStart }),
    ).toHaveLength(1);
  });

  it("says when no email could be sent", async () => {
    apiPost.mockResolvedValue(ok({ purchase: DONE, emailed: false }));
    show([PACK]);
    await press(copy.withdrawStart);
    await press(copy.withdrawConfirm);

    await screen.findByText(/We refund \$7 with/);
    expect(screen.queryByText(copy.withdrawEmailed)).toBeNull();
    expect(screen.getByText(copy.withdrawNotEmailed)).toBeInTheDocument();
  });

  it("says nothing of the email when a repeated request does not know", async () => {
    apiPost.mockResolvedValue(ok({ purchase: DONE, emailed: null }));
    show([PACK]);
    await press(copy.withdrawStart);
    await press(copy.withdrawConfirm);

    await screen.findByText(/We refund \$7 with/);
    expect(screen.queryByText(copy.withdrawEmailed)).toBeNull();
    expect(screen.queryByText(copy.withdrawNotEmailed)).toBeNull();
  });

  it("sends one request while it waits for the answer", async () => {
    let answer: (value: unknown) => void = () => {};
    apiPost.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    show([PACK]);
    await press(copy.withdrawStart);
    await press(copy.withdrawConfirm);
    await press(copy.withdrawWorking);

    expect(apiPost).toHaveBeenCalledTimes(1);
    await act(async () => answer(ok({ purchase: DONE, emailed: false })));
  });

  it("reads again when the answer got lost, and believes the server", async () => {
    apiPost.mockRejectedValue(new Error("lost"));
    apiGet.mockResolvedValue(ok({ purchases: [DONE] }));
    show([PACK]);
    await press(copy.withdrawStart);
    await press(copy.withdrawConfirm);

    expect(await screen.findByText(/We refund \$7 with/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("does not claim to know when nothing could be read", async () => {
    apiPost.mockRejectedValue(new Error("offline"));
    show([PACK]);
    await press(copy.withdrawStart);
    await press(copy.withdrawConfirm);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      copy.withdrawUnknown,
    );
  });

  it("says that it failed and lets the person try again", async () => {
    apiPost.mockRejectedValue(new Error("refused"));
    apiGet.mockResolvedValue(ok({ purchases: [PACK] }));
    show([PACK]);
    await press(copy.withdrawStart);
    await press(copy.withdrawConfirm);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      copy.withdrawFailed,
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: copy.withdrawConfirm }),
      ).toHaveAttribute("aria-disabled", "false"),
    );
  });
});
