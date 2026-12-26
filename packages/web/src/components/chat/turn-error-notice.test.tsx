/**
 * R9-316 / ASK-50: <TurnErrorNotice>, the line under the conversation when a
 * turn's stream ended with an `error` frame.
 *
 * A delivered-but-unsaved turn shows the server's own sentence (the answer was
 * delivered, so do not send it again), in a calm tone, not the generic
 * "something went wrong" line. Every other failure keeps that line.
 */
import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it } from "vitest";
import messages from "@/i18n/messages/en.json";
import { ApiError, readRateLimit } from "@/lib/api/client";
import type { TurnError } from "@/lib/chat/turn-error";
import { TurnErrorNotice } from "./turn-error-notice";

const UNSAVED_MESSAGE =
  "The answer above was delivered, but it could not be saved to this conversation, so there is no need to send it again.";

function renderNotice(turnError: TurnError | null) {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <TurnErrorNotice turnError={turnError} />
    </NextIntlClientProvider>,
  );
}

describe("TurnErrorNotice", () => {
  it("shows the delivered notice for a turn_unsaved frame", () => {
    renderNotice({
      code: "turn_unsaved",
      message: UNSAVED_MESSAGE,
      userFacing: true,
    });
    const notice = screen.getByText(UNSAVED_MESSAGE);
    expect(notice.getAttribute("data-slot")).toBe("turn-unsaved-notice");
    expect(notice.className).not.toContain("text-destructive");
    expect(screen.queryByText(messages.chat.error, { exact: true })).toBeNull();
  });

  it("falls back to its own copy when the frame carries no message", () => {
    renderNotice({ code: "turn_unsaved", message: null, userFacing: true });
    expect(screen.getByText(messages.chat.turnUnsaved)).toBeTruthy();
  });

  it("keeps the generic error line for any other failure", () => {
    renderNotice({ code: "turn_failed", message: "boom", userFacing: false });
    expect(screen.getByText(messages.chat.error)).toBeTruthy();
    expect(screen.queryByText("boom")).toBeNull();
  });

  it("keeps the generic error line for a transport failure with no frame", () => {
    renderNotice(null);
    expect(screen.getByText(messages.chat.error)).toBeTruthy();
  });
});

describe("TurnErrorNotice: why a message was refused (R9-430)", () => {
  const chat = messages.chat;
  const refused = (status: number, error: string, detail: string) =>
    new ApiError(status, { error, detail }, readRateLimit(new Headers()));

  function renderCause(cause: unknown, reloaded = false) {
    return render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <TurnErrorNotice turnError={null} cause={cause} reloaded={reloaded} />
      </NextIntlClientProvider>,
    );
  }

  it("shows the server's sentence and the way to billing without credits", () => {
    const { container } = renderCause(
      refused(402, "credits_exhausted", "You're out of credits."),
    );
    expect(container.textContent).toContain("You're out of credits.");
    const link = screen.getByRole("link", { name: chat.openBilling });
    expect(link.getAttribute("href")).toBe("/settings/billing");
  });

  it.each([
    [409, "turn_already_active"],
    [429, "concurrency_capped"],
  ])("shows the server's sentence for %i, without a link", (status, code) => {
    renderCause(refused(status, code, "The reason."));
    expect(screen.getByText("The reason.")).toBeTruthy();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("does not show the technical words of the message limit", () => {
    renderCause(refused(429, "rate_limit_exceeded", "rate limit exceeded"));
    expect(screen.getByText(chat.tooMany)).toBeTruthy();
  });

  it("shows a failed turn's sentence when the server meant it for people", () => {
    renderNotice({ code: "turn_failed", message: "Busy.", userFacing: true });
    expect(screen.getByText("Busy.")).toBeTruthy();
  });

  it("says that the conversation was reloaded only when it was", () => {
    const { unmount } = renderCause(new TypeError("Failed to fetch"));
    expect(screen.getByText(chat.error)).toBeTruthy();
    expect(chat.error).not.toContain("reloaded");
    unmount();
    renderCause(new TypeError("network error"), true);
    expect(screen.getByText(chat.errorReloaded)).toBeTruthy();
  });
});

describe("TurnErrorNotice: a help line (R9-493)", () => {
  const cause = (context?: Record<string, string>) =>
    new ApiError(
      402,
      { error: "credits_exhausted", detail: "No credits.", context },
      readRateLimit(new Headers()),
    );
  const show = (error: unknown, over = false) =>
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <TurnErrorNotice turnError={null} cause={error} over={over} />
      </NextIntlClientProvider>,
    );

  it("stands before the reason, not in the colour of an error", () => {
    const { container } = show(cause({ help_line: "You are not alone." }));
    const line = screen.getByText("You are not alone.");
    expect(line.className).not.toContain("text-destructive");
    expect(container.textContent).toMatch(/^You are not alone\.No credits\./);
    expect(screen.getByRole("link").getAttribute("href")).toBe(
      "/settings/billing",
    );
  });

  it("stays alone when the reason is over", () => {
    const { container } = show(
      cause({ help_line: "You are not alone." }),
      true,
    );
    expect(container.textContent).toBe("You are not alone.");
  });

  it("stays beside what became of the other answer", () => {
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <TurnErrorNotice
          turnError={{
            code: "turn_unsaved",
            message: UNSAVED_MESSAGE,
            userFacing: true,
          }}
          cause={cause({ help_line: "You are not alone." })}
          over
        />
      </NextIntlClientProvider>,
    );
    expect(screen.getByText("You are not alone.")).toBeTruthy();
    expect(screen.getByText(UNSAVED_MESSAGE)).toBeTruthy();
    expect(screen.queryByText("No credits.")).toBeNull();
  });

  it("does not name the old reason when the other answer failed", () => {
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <TurnErrorNotice
          turnError={{ code: "turn_failed", message: null, userFacing: false }}
          cause={cause({ help_line: "You are not alone." })}
          over
        />
      </NextIntlClientProvider>,
    );
    expect(screen.getByText(messages.chat.error)).toBeTruthy();
    expect(screen.queryByText("No credits.")).toBeNull();
  });

  it("is absent when the API sent none", () => {
    const { container } = show(cause({ balance: "0" }));
    expect(container.querySelector('[data-slot="help-line"]')).toBeNull();
    expect(container.textContent).toContain("No credits.");
  });
});

describe("turnUnsaved copy", () => {
  it("matches the server sentence and never claims a charge", () => {
    expect(messages.chat.turnUnsaved).toBe(UNSAVED_MESSAGE);
    expect(messages.chat.turnUnsaved.toLowerCase()).not.toContain("charged");
  });

  it("uses no long dashes", () => {
    expect(messages.chat.turnUnsaved).not.toMatch(/[\u2013\u2014]/);
  });
});
