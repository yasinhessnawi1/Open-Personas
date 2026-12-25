/**
 * R9-422: the saved time zone can be seen and corrected in Settings.
 *
 * The app saves the browser's zone once. After a move nobody could change it, so every time
 * somebody said or typed was booked in the old country. The other mistake to guard against is
 * switching without being asked, which would move the times of somebody on a trip.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { TimezoneSetting } from "./timezone-setting";

const api = vi.hoisted(() => ({ GET: vi.fn(), PATCH: vi.fn() }));
vi.mock("@/lib/api/use-api", () => ({ useApi: () => api }));
vi.mock("@/lib/timezone", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/timezone")>()),
  browserTimezone: () => "America/New_York",
}));

const ok = (timezone: string | null) => ({
  data: { id: "u1", timezone },
  response: new Response(null, { status: 200 }),
});
const down = () => ({
  error: { detail: "down" },
  response: new Response(null, { status: 503 }),
});

function open() {
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <TimezoneSetting />
    </NextIntlClientProvider>,
  );
}

const field = () => screen.findByLabelText<HTMLSelectElement>("Time zone");
const switchButton = () =>
  screen.queryByRole("button", { name: "Switch to America/New_York" });

describe("TimezoneSetting", () => {
  beforeEach(() => {
    api.GET.mockReset();
    api.PATCH.mockReset();
    api.PATCH.mockImplementation(
      async (_path: string, { body }: { body: { timezone: string } }) =>
        ok(body.timezone),
    );
  });

  it("shows the saved zone and saves another one that is chosen", async () => {
    api.GET.mockResolvedValue(ok("America/New_York"));
    open();
    const select = await field();
    expect(select.value).toBe("America/New_York");
    expect(switchButton()).toBeNull();

    fireEvent.change(select, { target: { value: "Asia/Tokyo" } });

    await waitFor(() => expect(select.value).toBe("Asia/Tokyo"));
    expect(api.PATCH.mock.calls).toEqual([
      ["/v1/me/profile", { body: { timezone: "Asia/Tokyo" } }],
    ]);
  });

  it("says when the browser is in another zone, and switches only when pressed", async () => {
    api.GET.mockResolvedValue(ok("Europe/Oslo"));
    open();
    const select = await field();
    expect(
      screen.getByText("This browser is in America/New_York."),
    ).toBeInTheDocument();
    expect(select.value).toBe("Europe/Oslo");
    expect(api.PATCH).not.toHaveBeenCalled();

    fireEvent.click(switchButton() as HTMLElement);

    await waitFor(() => expect(select.value).toBe("America/New_York"));
    expect(api.PATCH).toHaveBeenCalledTimes(1);
    expect(switchButton()).toBeNull();
  });

  it("offers the browser's zone when none is saved", async () => {
    api.GET.mockResolvedValue(ok(null));
    open();
    expect((await field()).value).toBe("");
    expect(switchButton()).toBeInTheDocument();
  });

  it("keeps the saved zone and says so when saving fails", async () => {
    api.GET.mockResolvedValue(ok("Europe/Oslo"));
    api.PATCH.mockResolvedValue(down());
    open();
    const select = await field();
    fireEvent.click(switchButton() as HTMLElement);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Your time zone did not change.",
    );
    expect(select.value).toBe("Europe/Oslo");
  });

  it("shows nothing when the profile cannot be read", async () => {
    api.GET.mockResolvedValue(down());
    open();
    await waitFor(() => expect(api.GET).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByLabelText("Time zone")).toBeNull();
  });
});
