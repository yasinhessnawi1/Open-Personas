/**
 * The first-message gate for the sensitive-data question (D-OWNER-12-10-b, ruling 8).
 *
 * What these guard:
 * 1. **Nothing is sent before the answer is known.** While the profile read is pending the
 *    gate holds the composer, so a slow read cannot let a first message out unasked.
 * 2. **It asks until there is an answer.** No answer, an answer to older wording, or a failed
 *    read (asking is the safe side) opens the dialog; a current answer never does.
 * 3. **See, then grant.** The dialog shows what sensitive data is, why personas process it,
 *    how to delete it and what Not now means, before either button; the buttons record
 *    exactly that wording, and the answer releases the composer.
 * 4. **No silent dismissal.** An alert dialog: Escape does not close it, and a failed save
 *    keeps it open and is announced.
 * 5. **Where nothing asks, nothing waits** (the community edition).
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
import {
  SensitiveDataConsentGate,
  useSensitiveDataReady,
} from "./sensitive-data-consent-gate";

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

const ANSWERED = profile({
  sensitive_data_consent: "declined",
  sensitive_data_consent_at: "2026-12-10T09:00:00Z",
  sensitive_data_consent_version: SENSITIVE_DATA_CONSENT_VERSION,
});

/** Stands in for the composer: says whether it may send. */
function Composer() {
  const ready = useSensitiveDataReady();
  return <p data-slot="composer" data-ready={String(ready)} />;
}

function renderGate(enabled = true) {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <SensitiveDataConsentGate enabled={enabled}>
        <Composer />
      </SensitiveDataConsentGate>
    </NextIntlClientProvider>,
  );
}

function dialog(): HTMLElement | null {
  return document.querySelector('[data-slot="sensitive-data-dialog"]');
}

function ready(): string | null {
  return (
    document
      .querySelector('[data-slot="composer"]')
      ?.getAttribute("data-ready") ?? null
  );
}

afterEach(() => {
  apiGet.mockReset();
  apiPut.mockReset();
});

describe("sensitive-data consent gate", () => {
  it("holds the composer while the profile read is still pending", async () => {
    apiGet.mockReturnValue(new Promise(() => {}));
    renderGate();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith("/v1/me/profile"));
    expect(ready()).toBe("false");
    expect(dialog()).toBeNull();
  });

  it("asks a user who has not answered, and holds the composer meanwhile", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    renderGate();
    await waitFor(() => expect(dialog()).not.toBeNull());
    expect(ready()).toBe("false");
  });

  it("asks when the profile cannot be read: asking is the safe side", async () => {
    apiGet.mockRejectedValue(new Error("network"));
    renderGate();
    await waitFor(() => expect(dialog()).not.toBeNull());
    expect(ready()).toBe("false");
  });

  it("never asks a user whose answer is to the current wording", async () => {
    apiGet.mockResolvedValue(ok(ANSWERED));
    renderGate();
    await waitFor(() => expect(ready()).toBe("true"));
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
    renderGate();
    await waitFor(() => expect(dialog()).not.toBeNull());
  });

  it("is an alert dialog that shows what, why, how to delete and Not now first", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    renderGate();
    await waitFor(() => expect(dialog()).not.toBeNull());
    expect(dialog()?.getAttribute("role")).toBe("alertdialog");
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
    "records %s with the wording shown, closes and releases the composer",
    async (label, choice) => {
      apiGet.mockResolvedValue(ok(profile()));
      apiPut.mockResolvedValue(
        ok({ ...ANSWERED, sensitive_data_consent: choice }),
      );
      renderGate();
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
      expect(ready()).toBe("true");
    },
  );

  it("stays open and announces it when the answer cannot be saved", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    apiPut.mockRejectedValue(new Error("500"));
    renderGate();
    await waitFor(() => expect(dialog()).not.toBeNull());

    fireEvent.click(screen.getByRole("button", { name: "I agree" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe(messages.sensitiveData.saveFailed);
    expect(dialog()).not.toBeNull();
    expect(ready()).toBe("false");
  });

  it("does not close on Escape: an answer is what closes it", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    renderGate();
    await waitFor(() => expect(dialog()).not.toBeNull());

    fireEvent.keyDown(dialog() as HTMLElement, { key: "Escape" });

    await new Promise((r) => setTimeout(r, 50));
    expect(dialog()).not.toBeNull();
    expect(apiPut).not.toHaveBeenCalled();
  });

  it("opens on an answer recorded elsewhere in the session (the Settings card)", async () => {
    apiGet.mockResolvedValue(ok(profile()));
    renderGate();
    await waitFor(() => expect(dialog()).not.toBeNull());

    act(() => publishSensitiveDataAnswer(ANSWERED));

    await waitFor(() => expect(dialog()).toBeNull());
    expect(ready()).toBe("true");
  });

  it("holds nothing and asks nothing where it is not enabled", () => {
    renderGate(false);
    expect(ready()).toBe("true");
    expect(dialog()).toBeNull();
    expect(apiGet).not.toHaveBeenCalled();
  });
});
