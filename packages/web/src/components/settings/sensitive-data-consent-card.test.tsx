/**
 * Settings: change the sensitive-data answer later (D-OWNER-12-10-b ruling 8; GDPR
 * Article 7(3)).
 *
 * Withdrawing has to be as easy as giving: one button either way, on the same page, with
 * the same explanation shown above it (see-then-grant). The card states the recorded
 * answer and its date, so the user can see what is on record.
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
import {
  publishSensitiveDataAnswer,
  SENSITIVE_DATA_CONSENT_VERSION,
} from "@/lib/sensitive-data-consent";
import { SensitiveDataConsentCard } from "./sensitive-data-consent-card";

const apiGet = vi.fn();
const apiPut = vi.fn();

// One client for every render, as the real hook gives: a fresh object per render would
// re-run the profile read after each answer.
const api = { GET: apiGet, PUT: apiPut };

vi.mock("@/lib/api/use-api", () => ({
  useApi: () => api,
}));

function ok(data: unknown) {
  return { response: new Response(null, { status: 200 }), data };
}

function profile(overrides: Record<string, unknown> = {}) {
  return {
    id: "u1",
    created_at: "2026-12-01T00:00:00Z",
    sensitive_data_consent: null,
    sensitive_data_consent_at: null,
    sensitive_data_consent_version: null,
    ...overrides,
  };
}

const AGREED = profile({
  sensitive_data_consent: "agreed",
  sensitive_data_consent_at: "2026-12-10T09:00:00Z",
  sensitive_data_consent_version: SENSITIVE_DATA_CONSENT_VERSION,
});
const DECLINED = { ...AGREED, sensitive_data_consent: "declined" };

function renderCard() {
  return render(
    <NextIntlClientProvider locale="en" messages={messages} timeZone="UTC">
      <SensitiveDataConsentCard />
    </NextIntlClientProvider>,
  );
}

function card(): HTMLElement | null {
  return document.querySelector('[data-slot="sensitive-data-card"]');
}

afterEach(() => {
  apiGet.mockReset();
  apiPut.mockReset();
});

describe("sensitive-data consent card", () => {
  it("shows the same explanation the dialog shows, Not now note included", async () => {
    apiGet.mockResolvedValue(ok(AGREED));
    renderCard();
    await waitFor(() => expect(card()).not.toBeNull());
    const text = card()?.textContent ?? "";
    for (const key of ["what", "why", "delete", "notNowNote"] as const) {
      expect(text).toContain(messages.sensitiveData[key]);
    }
  });

  it("states an agreement and its date, and withdraws it in one click", async () => {
    apiGet.mockResolvedValue(ok(AGREED));
    apiPut.mockResolvedValue(ok(DECLINED));
    renderCard();
    await waitFor(() => expect(card()).not.toBeNull());
    expect(card()?.textContent).toMatch(/You agreed on .*2026/);

    fireEvent.click(
      screen.getByRole("button", { name: "Withdraw my consent" }),
    );

    await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
    expect(apiPut.mock.calls[0][1].body).toEqual({
      choice: "declined",
      wording_version: SENSITIVE_DATA_CONSENT_VERSION,
    });
    await waitFor(() =>
      expect(card()?.textContent).toMatch(/You chose Not now on/),
    );
  });

  it("gives consent in one click after Not now", async () => {
    apiGet.mockResolvedValue(ok(DECLINED));
    apiPut.mockResolvedValue(ok(AGREED));
    renderCard();
    await waitFor(() => expect(card()).not.toBeNull());
    expect(
      screen.queryByRole("button", { name: "Withdraw my consent" }),
    ).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "I agree" }));

    await waitFor(() => expect(apiPut).toHaveBeenCalledTimes(1));
    expect(apiPut.mock.calls[0][1].body).toEqual({
      choice: "agreed",
      wording_version: SENSITIVE_DATA_CONSENT_VERSION,
    });
  });

  it("offers both answers when there is none yet", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    renderCard();
    await waitFor(() => expect(card()).not.toBeNull());
    expect(card()?.textContent).toContain(messages.sensitiveData.statusNone);
    expect(screen.getByRole("button", { name: "I agree" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Not now" })).toBeTruthy();
  });

  it("keeps the recorded answer and says so when a change fails", async () => {
    apiGet.mockResolvedValue(ok(AGREED));
    apiPut.mockRejectedValue(new Error("500"));
    renderCard();
    await waitFor(() => expect(card()).not.toBeNull());

    fireEvent.click(
      screen.getByRole("button", { name: "Withdraw my consent" }),
    );

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe(messages.sensitiveData.saveFailed);
    expect(card()?.textContent).toMatch(/You agreed on/);
  });

  it("shows an answer given in the dialog during the same session", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    renderCard();
    await waitFor(() => expect(card()).not.toBeNull());
    expect(card()?.textContent).toContain(messages.sensitiveData.statusNone);

    act(() => publishSensitiveDataAnswer(AGREED));

    await waitFor(() => expect(card()?.textContent).toMatch(/You agreed on/));
    expect(
      screen.getByRole("button", { name: "Withdraw my consent" }),
    ).toBeTruthy();
    expect(apiGet).toHaveBeenCalledTimes(1);
  });
});
