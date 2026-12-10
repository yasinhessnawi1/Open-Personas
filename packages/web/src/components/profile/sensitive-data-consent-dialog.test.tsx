/**
 * The one-time sensitive-data question (D-OWNER-12-10-b, ruling 8).
 *
 * What these guard:
 * 1. **It asks until there is an answer.** No answer, or one given to older wording, opens
 *    the dialog; a current answer never does.
 * 2. **See, then grant.** The dialog shows what sensitive data is, why personas process it
 *    and how to delete it, before either button; the buttons record exactly that wording.
 * 3. **"Not now" is a real choice.** It is recorded like "I agree", it says the user can
 *    still chat, and it asks them not to share such data.
 * 4. **No silent dismissal.** Escape does not close it, and a failed save keeps it open
 *    with an honest message.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { SENSITIVE_DATA_CONSENT_VERSION } from "@/lib/sensitive-data-consent";
import { SensitiveDataConsentDialog } from "./sensitive-data-consent-dialog";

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

function renderDialog() {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <SensitiveDataConsentDialog />
    </NextIntlClientProvider>,
  );
}

function dialog(): HTMLElement | null {
  return document.querySelector('[data-slot="sensitive-data-dialog"]');
}

afterEach(() => {
  apiGet.mockReset();
  apiPut.mockReset();
});

describe("sensitive-data consent dialog", () => {
  it("asks a user who has not answered", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    renderDialog();
    await waitFor(() => expect(dialog()).not.toBeNull());
    expect(apiGet).toHaveBeenCalledWith("/v1/me/profile");
  });

  it("never asks a user whose answer is to the current wording", async () => {
    apiGet.mockResolvedValue(
      ok(
        profile({
          sensitive_data_consent: "declined",
          sensitive_data_consent_at: "2026-12-10T09:00:00Z",
          sensitive_data_consent_version: SENSITIVE_DATA_CONSENT_VERSION,
        }),
      ),
    );
    renderDialog();
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    expect(dialog()).toBeNull();
  });

  it("asks again when the answer was given to older wording", async () => {
    apiGet.mockResolvedValue(
      ok(
        profile({
          sensitive_data_consent: "agreed",
          sensitive_data_consent_version: "sensitive-data-2020-01-01",
        }),
      ),
    );
    renderDialog();
    await waitFor(() => expect(dialog()).not.toBeNull());
  });

  it("shows what, why and how to delete before the two choices", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    renderDialog();
    await waitFor(() => expect(dialog()).not.toBeNull());
    const text = dialog()?.textContent ?? "";
    for (const key of ["what", "why", "delete", "notNowNote"] as const) {
      expect(text).toContain(messages.sensitiveData[key]);
    }
    expect(screen.getByRole("button", { name: "I agree" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Not now" })).toBeTruthy();
  });

  it.each([
    ["I agree", "agreed"],
    ["Not now", "declined"],
  ])(
    "records %s with the wording shown, then closes",
    async (label, choice) => {
      apiGet.mockResolvedValue(ok(profile()));
      apiPut.mockResolvedValue(ok(profile({ sensitive_data_consent: choice })));
      renderDialog();
      await waitFor(() => expect(dialog()).not.toBeNull());

      fireEvent.click(screen.getByRole("button", { name: label }));

      await waitFor(() => expect(apiPut).toHaveBeenCalled());
      const [path, init] = apiPut.mock.calls[0];
      expect(path).toBe("/v1/me/sensitive-data-consent");
      expect(init.body).toEqual({
        choice,
        wording_version: SENSITIVE_DATA_CONSENT_VERSION,
      });
      await waitFor(() => expect(dialog()).toBeNull());
    },
  );

  it("stays open and says so when the answer cannot be saved", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    apiPut.mockRejectedValue(new Error("500"));
    renderDialog();
    await waitFor(() => expect(dialog()).not.toBeNull());

    fireEvent.click(screen.getByRole("button", { name: "I agree" }));

    await waitFor(() =>
      expect(screen.getByText(messages.sensitiveData.saveFailed)).toBeTruthy(),
    );
    expect(dialog()).not.toBeNull();
  });

  it("does not close on Escape: an answer is what closes it", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    renderDialog();
    await waitFor(() => expect(dialog()).not.toBeNull());

    fireEvent.keyDown(dialog() as HTMLElement, { key: "Escape" });

    await new Promise((r) => setTimeout(r, 50));
    expect(dialog()).not.toBeNull();
    expect(apiPut).not.toHaveBeenCalled();
  });

  it("stays out of the way when the profile cannot be read", async () => {
    // A failed read must never block the app behind a modal it cannot resolve.
    apiGet.mockRejectedValue(new Error("network"));
    renderDialog();
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    expect(dialog()).toBeNull();
  });
});
