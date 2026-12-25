/**
 * The limit for background work in Settings, Usage (R9-094).
 *
 * What the browser may claim is what the server says is stored: before a choice is saved, after
 * one was refused, and after an answer got lost on the way.
 */

import { act, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { components } from "@/lib/api/schema";
import { BackgroundLimitSetting } from "./background-limit-setting";

type Month = components["schemas"]["MonthUsageResponse"];

const { apiGet, apiPatch, refresh } = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPatch: vi.fn(),
  refresh: vi.fn(),
}));

vi.mock("@/lib/api/use-api", () => {
  const api = { GET: apiGet, PATCH: apiPatch };
  return { useApi: () => api };
});
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }) }));

const copy = messages.settings;

const OPEN: Month = {
  as_of: "2026-12-20T10:00:00Z",
  month_start: "2026-12-01T00:00:00Z",
  month_end: "2027-01-01T00:00:00Z",
  month_credits: 300,
  spent: [],
  background_used: 45,
  limit: 150,
  limit_enabled: true,
  paused_until: null,
};
const PAUSED: Month = {
  ...OPEN,
  background_used: 152,
  paused_until: OPEN.month_end,
};
const CONTINUED: Month = { ...PAUSED, paused_until: null };
const OFF: Month = { ...CONTINUED, limit_enabled: false };

/** An answer the server gives at 10:05, five minutes after the page was read. */
const ok = (month: Month) => ({
  response: new Response(null, { status: 200 }),
  data: { ...month, as_of: "2026-12-20T10:05:00Z" },
});

const card = (initial: Month) => (
  <NextIntlClientProvider locale="en" timeZone="UTC" messages={messages}>
    <BackgroundLimitSetting initial={initial} />
  </NextIntlClientProvider>
);
const show = (initial: Month) => render(card(initial));

const theSwitch = () =>
  screen.getByRole("switch", { name: copy.backgroundLimitSwitch });
const theButton = () =>
  screen.queryByRole("button", { name: copy.backgroundLimitContinue });
const isOn = () => theSwitch().getAttribute("aria-checked") === "true";

beforeEach(() => {
  apiGet.mockReset().mockRejectedValue(new Error("offline"));
  apiPatch.mockReset();
  refresh.mockReset();
});

describe("what the card says", () => {
  it("gives the amount and the limit in dollars, with nothing to continue", () => {
    show(OPEN);
    expect(
      screen.getByText("Background work: $0.45 of $1.50 this month."),
    ).toBeInTheDocument();
    expect(screen.getByText(copy.backgroundLimitWhat)).toBeInTheDocument();
    expect(screen.queryByText(copy.backgroundLimitPaused)).toBeNull();
    expect(theButton()).toBeNull();
    expect(isOn()).toBe(true);
  });

  it("says what a pause means, and what the button does", () => {
    show(PAUSED);
    expect(screen.getByText(copy.backgroundLimitPaused)).toBeInTheDocument();
    expect(theButton()).toHaveAccessibleDescription(
      copy.backgroundLimitContinueHint,
    );
  });

  it("says why it is above the limit and not paused", () => {
    show(CONTINUED);
    expect(screen.getByText(copy.backgroundLimitContinued)).toBeInTheDocument();
    expect(theButton()).toBeNull();
  });

  it("shows the switch off, and no limit, when the limit is off", () => {
    show(OFF);
    expect(isOn()).toBe(false);
    expect(
      screen.getByText("Background work: $1.52 this month."),
    ).toBeInTheDocument();
    expect(theSwitch()).toHaveAccessibleDescription(
      copy.backgroundLimitSwitchHint,
    );
    expect(screen.queryByText(copy.backgroundLimitContinued)).toBeNull();
    expect(theButton()).toBeNull();
  });

  it("shows nothing at all where there is no limit", () => {
    const { container } = show({ ...PAUSED, limit: null });
    expect(container).toBeEmptyDOMElement();
  });
});

describe("Continue this month", () => {
  it("names the month on the page, and leaves the keyboard where Enter does nothing", async () => {
    apiPatch.mockResolvedValue(ok(CONTINUED));
    show(PAUSED);
    theButton()?.focus();
    act(() => theButton()?.click());

    await waitFor(() => expect(theButton()).toBeNull());
    expect(apiPatch).toHaveBeenCalledWith("/v1/me/background-limit", {
      body: { continue_month: PAUSED.month_start },
    });
    expect(screen.queryByText(copy.backgroundLimitPaused)).toBeNull();
    const focused = document.activeElement as HTMLElement;
    expect(focused).toHaveTextContent("Background work: $1.52 of $1.50");
    act(() => focused.click());
    expect(focused.closest("button, a")).toBeNull();
    expect(apiPatch).toHaveBeenCalledTimes(1);
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("shows the new month when the old one was over", async () => {
    const next = {
      ...OPEN,
      month_start: OPEN.month_end,
      month_end: "2027-02-01T00:00:00Z",
      background_used: 0,
    };
    apiPatch.mockResolvedValue(ok(next));
    show(PAUSED);
    act(() => theButton()?.click());

    expect(await screen.findByText(/\$0 of \$1\.50/)).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    // The rest of the card is still about the old month.
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("says so when the month had moved on and the new one is paused too", async () => {
    const next = {
      ...PAUSED,
      month_start: OPEN.month_end,
      month_end: "2027-02-01T00:00:00Z",
      paused_until: "2027-02-01T00:00:00Z",
    };
    apiPatch.mockResolvedValue(ok(next));
    show(PAUSED);
    theButton()?.focus();
    act(() => theButton()?.click());

    expect(await screen.findByRole("alert")).toHaveTextContent(
      copy.backgroundLimitMonthMoved,
    );
    // The button now stands for another month, so Enter must be pressed on purpose.
    expect(theButton()).not.toHaveFocus();
    act(() => theButton()?.click());
    await waitFor(() => expect(apiPatch).toHaveBeenCalledTimes(2));
    expect(apiPatch.mock.calls[1][1].body).toEqual({
      continue_month: next.month_start,
    });
  });

  it("takes a lost answer for what it was when the month is stored as going on", async () => {
    apiPatch.mockRejectedValue(new Error("connection lost"));
    apiGet.mockResolvedValue(ok(CONTINUED));
    show(PAUSED);
    act(() => theButton()?.click());

    expect(
      await screen.findByText(copy.backgroundLimitContinued),
    ).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("stays, with a reason, when it was refused, until a retry works", async () => {
    apiPatch.mockRejectedValue(new Error("500"));
    apiGet.mockResolvedValue(ok(PAUSED));
    show(PAUSED);
    act(() => theButton()?.click());

    expect(await screen.findByRole("alert")).toHaveTextContent(
      copy.backgroundLimitFailed,
    );
    expect(theButton()).toBeInTheDocument();

    apiPatch.mockResolvedValue(ok(CONTINUED));
    act(() => theButton()?.click());
    await waitFor(() => expect(theButton()).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("the switch", () => {
  it("keeps the stored state while it saves, and takes no second press", async () => {
    let answer: (value: unknown) => void = () => {};
    apiPatch.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    show(PAUSED);
    act(() => theSwitch().click());

    expect(isOn()).toBe(true);
    expect(theSwitch()).toHaveAttribute("aria-disabled", "true");
    act(() => theSwitch().click());
    act(() => theButton()?.click());
    expect(apiPatch).toHaveBeenCalledTimes(1);
    expect(apiPatch.mock.calls[0][1].body).toEqual({ enabled: false });

    await act(async () => answer(ok(OFF)));
    expect(isOn()).toBe(false);
    expect(theSwitch()).toHaveAttribute("aria-disabled", "false");
  });

  it("switches the limit on again", async () => {
    apiPatch.mockResolvedValue(ok(PAUSED));
    show(OFF);
    act(() => theSwitch().click());

    await waitFor(() => expect(isOn()).toBe(true));
    expect(apiPatch.mock.calls[0][1].body).toEqual({ enabled: true });
    expect(theButton()).toBeInTheDocument();
    // Without this, Back would show the page the browser kept from before.
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("keeps what was saved when a page read before that arrives late", async () => {
    apiPatch.mockResolvedValue(ok(OFF));
    const { rerender } = show(PAUSED);
    act(() => theSwitch().click());
    await waitFor(() => expect(isOn()).toBe(false));

    rerender(card({ ...PAUSED, as_of: "2026-12-20T10:04:59Z" }));
    expect(isOn()).toBe(false);

    // One read after it is the newer truth, for instance a change in another tab.
    rerender(card({ ...PAUSED, as_of: "2026-12-20T10:05:01Z" }));
    expect(isOn()).toBe(true);
  });

  it("does not move when the change was not saved, and says so", async () => {
    apiPatch.mockRejectedValue(new Error("500"));
    apiGet.mockResolvedValue(ok(OPEN));
    show(OPEN);
    act(() => theSwitch().click());

    expect(await screen.findByRole("alert")).toHaveTextContent(
      copy.backgroundLimitFailed,
    );
    expect(isOn()).toBe(true);
  });

  it("moves when the change was saved and only the answer got lost", async () => {
    apiPatch.mockRejectedValue(new Error("connection lost"));
    apiGet.mockResolvedValue(ok(OFF));
    show(PAUSED);
    act(() => theSwitch().click());

    await waitFor(() => expect(isOn()).toBe(false));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("claims neither when nobody can say what is stored", async () => {
    apiPatch.mockRejectedValue(new Error("offline"));
    show(OPEN);
    act(() => theSwitch().click());

    expect(await screen.findByRole("alert")).toHaveTextContent(
      copy.backgroundLimitUnknown,
    );
    expect(isOn()).toBe(true);
  });

  it("goes away when the operator took the limit away meanwhile", async () => {
    apiPatch.mockRejectedValue(new Error("404"));
    apiGet.mockResolvedValue(
      ok({ ...OPEN, limit: null, limit_enabled: null, paused_until: null }),
    );
    const { container } = show(OPEN);
    act(() => theSwitch().click());

    await waitFor(() => expect(container).toBeEmptyDOMElement());
  });
});
