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
import type { TurnError } from "@/lib/chat/turn-error";
import { TurnErrorNotice } from "./turn-error-notice";

const UNSAVED_MESSAGE =
  "Your answer above was delivered, but it could not be saved to this conversation, so there is no need to send it again.";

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

describe("turnUnsaved copy", () => {
  it("matches the server sentence and never claims a charge", () => {
    expect(messages.chat.turnUnsaved).toBe(UNSAVED_MESSAGE);
    expect(messages.chat.turnUnsaved.toLowerCase()).not.toContain("charged");
  });

  it("uses no long dashes", () => {
    expect(messages.chat.turnUnsaved).not.toMatch(/[\u2013\u2014]/);
  });
});
