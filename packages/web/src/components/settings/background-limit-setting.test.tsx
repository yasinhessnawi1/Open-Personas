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

const ok = (data: unknown) => ({
  response: new Response(null, { status: 200 }),
  data,
});

function show(initial: Month, timezone = "UTC") {
  return render(
    <NextIntlClientProvider locale="en" timeZone="UTC" messages={messages}>
      <BackgroundLimitSetting initial={initial} timezone={timezone} />
    </NextIntlClientProvider>,
  );
}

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
      screen.getByText(
        "Background work: $0.45 of $1.50 this month. A new month starts on January 1.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(copy.backgroundLimitPaused)).toBeNull();
    expect(theButton()).toBeNull();
    expect(isOn()).toBe(true);
  });

  it("names the day the month turns in the person's own zone", () => {
    show(OPEN, "America/New_York");
    expect(screen.getByText(/starts on December 31\./)).toBeInTheDocument();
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

  it("shows the switch off when the limit is off", () => {
    show(OFF);
    expect(isOn()).toBe(false);
    expect(screen.queryByText(copy.backgroundLimitContinued)).toBeNull();
    expect(theButton()).toBeNull();
  });

  it("shows nothing at all where there is no limit", () => {
    const { container } = show({ ...PAUSED, limit: null });
    expect(container).toBeEmptyDOMElement();
  });
});

describe("Continue this month", () => {
  it("names the month on the page, and keeps the keyboard in the card", async () => {
    apiPatch.mockResolvedValue(ok(CONTINUED));
    show(PAUSED);
    theButton()?.focus();
    act(() => theButton()?.click());

    await waitFor(() => expect(theButton()).toBeNull());
    expect(apiPatch).toHaveBeenCalledWith("/v1/me/background-limit", {
      body: { continue_month: PAUSED.month_start },
    });
    expect(screen.queryByText(copy.backgroundLimitPaused)).toBeNull();
    expect(theSwitch()).toHaveFocus();
    expect(refresh).not.toHaveBeenCalled();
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

    expect(
      await screen.findByText(/\$0 of \$1\.50 .* February 1\./),
    ).toBeInTheDocument();
    // The rest of the card is still about the old month.
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("stays, with a reason, when it was refused", async () => {
    apiPatch.mockRejectedValue(new Error("500"));
    apiGet.mockResolvedValue(ok(PAUSED));
    show(PAUSED);
    act(() => theButton()?.click());

    expect(await screen.findByRole("alert")).toHaveTextContent(
      copy.backgroundLimitFailed,
    );
    expect(theButton()).toBeInTheDocument();
    expect(theSwitch()).not.toHaveFocus();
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
