/**
 * Spec A6 (W4) — <ApprovalCard> tests: the safety properties, not polish.
 *
 * - **See-then-grant** — the Approve button is unreachable until the exact proposal is seen.
 * - **Faithful render** — the recorded arguments show verbatim (as text).
 * - **Calm reflection (A6-D-3)** — a race loser reflects "Already handled", never an error.
 */
import { fireEvent, render } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";

import messages from "@/i18n/messages/en.json";
import type { ApprovalOut } from "@/lib/api/approvals-client";

import {
  ApprovalCard,
  type CardResolution,
  reflectionKey,
} from "./approval-card";

const APPROVAL: ApprovalOut = {
  proposal_id: "p1",
  task_id: "t1",
  persona_id: "kai",
  tool_name: "send_email",
  arguments: {
    to: "bjorn@example.com",
    subject: "the deposit",
    body: "Hi Bjørn — please confirm the return.",
  },
  description: "Reply to the landlord about the deposit",
  categories: ["communicate_as_user"],
  created_at: new Date().toISOString(),
  expires_at: new Date(Date.now() + 2 * 86_400_000).toISOString(),
  status: "pending",
  edited: false,
  version: 1,
};

function renderCard(
  resolution: CardResolution | null = null,
  approval: ApprovalOut = APPROVAL,
) {
  const onDecide = vi.fn(async () => true);
  const utils = render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <ApprovalCard
        approval={approval}
        personaName="Kai"
        resolution={resolution}
        busy={false}
        onDecide={onDecide}
      />
    </NextIntlClientProvider>,
  );
  return { ...utils, onDecide };
}

describe("ApprovalCard", () => {
  it("gates the grant behind seeing the proposal (see-then-grant)", () => {
    const { getByText, queryByText } = renderCard();
    expect(getByText("Reply to the landlord about the deposit")).toBeTruthy();
    expect(queryByText("Approve")).toBeNull(); // not reachable while collapsed

    fireEvent.click(getByText("Review the request"));

    expect(getByText("Approve")).toBeTruthy(); // seen → grantable
    expect(getByText("bjorn@example.com")).toBeTruthy(); // faithful, verbatim
    expect(getByText("Hi Bjørn — please confirm the return.")).toBeTruthy();
  });

  it("approve fires an approve decision", () => {
    const { getByText, onDecide } = renderCard();
    fireEvent.click(getByText("Review the request"));
    fireEvent.click(getByText("Approve"));
    expect(onDecide).toHaveBeenCalledWith({ decision: "approve" });
  });

  it("reflects 'Already handled' from the durable record (never an error)", () => {
    const { getByText, queryByText } = renderCard({
      outcome: null,
      status: "consumed",
      note: "not_pending",
    });
    expect(getByText("Already handled.")).toBeTruthy();
    expect(queryByText("Review the request")).toBeNull(); // resolved → the card rests
  });

  it("reflects an approval", () => {
    const { getByText } = renderCard({
      outcome: "approve",
      status: "consumed",
      note: "",
    });
    expect(getByText("Approved.")).toBeTruthy();
  });

  // --- an approval the user edited (part1 F10) --------------------------------------------

  it("says whose version went out when an edit executed straight away", () => {
    // An immaterial edit: the floor let it run, so the server answers approve and consumed,
    // and the row on screen is still the one from before the edit (R9-431).
    const { getByText } = renderCard({
      outcome: "approve",
      status: "consumed",
      note: "",
      edited: true,
    });
    expect(getByText("Approved with your edits.")).toBeTruthy();
  });

  it("says on the way out which changes are asked again (R9-431)", () => {
    const { getByText, queryByText } = renderCard();
    fireEvent.click(getByText("Review the request"));
    expect(queryByText(messages.approvals.changeHint)).toBeNull();
    fireEvent.click(getByText("Change"));
    expect(getByText(messages.approvals.changeHint)).toBeTruthy();
    expect(getByText("Approve with my changes")).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/re-confirm/i);
  });

  it("sends the action as it stands on screen, edited or not (R9-431)", async () => {
    const { getByText, getByDisplayValue, findByText, onDecide } = renderCard();
    fireEvent.click(getByText("Review the request"));
    fireEvent.click(getByText("Change"));
    fireEvent.click(getByText("Approve with my changes"));
    // Not a plain yes: that would run whatever the server holds by now, seen or not.
    expect(onDecide).toHaveBeenLastCalledWith({
      decision: "modify",
      edited_arguments: APPROVAL.arguments,
    });

    fireEvent.click(await findByText("Change")); // the answer arrived, so the editor closed
    fireEvent.change(getByDisplayValue("the deposit"), {
      target: { value: "Our deposit" },
    });
    fireEvent.click(getByText("Approve with my changes"));
    expect(onDecide).toHaveBeenLastCalledWith({
      decision: "modify",
      edited_arguments: { ...APPROVAL.arguments, subject: "Our deposit" },
    });
  });

  it("says the same thing on a reopened card, with no live resolution at all", () => {
    // What /v1/approvals/handled hands a freshly loaded page: the row, and nothing else.
    const { getByText, queryByText } = renderCard(null, {
      ...APPROVAL,
      status: "consumed",
      edited: true,
    });
    expect(getByText("Approved with your edits.")).toBeTruthy();
    expect(queryByText("Review the request")).toBeNull(); // decided → the card rests
    expect(queryByText("Needs approval")).toBeNull(); // nothing is waiting on anyone
  });

  it("does not claim an edit for a reopened as-proposed approval", () => {
    const { getByText } = renderCard(null, {
      ...APPROVAL,
      status: "consumed",
      edited: false,
    });
    expect(getByText("Approved.")).toBeTruthy();
  });

  it("reflects a reopened denial and a reopened expiry", () => {
    expect(reflectionKey({ status: "denied", edited: false }, null)).toBe(
      "denied",
    );
    expect(reflectionKey({ status: "expired", edited: false }, null)).toBe(
      "expiredReflection",
    );
  });

  it("says that the action changed only while it still waits (R9-405)", () => {
    const changed = { outcome: null, status: "pending", note: "changed" };
    expect(reflectionKey({ status: "pending", edited: true }, changed)).toBe(
      "changed",
    );
    expect(reflectionKey({ status: "consumed", edited: true }, changed)).toBe(
      "approvedWithEdits",
    );
  });

  it("keeps the material edit open for its second confirmation", () => {
    // The one live answer that leaves the proposal pending: it must NOT read as approved.
    expect(
      reflectionKey(
        { status: "pending", edited: true },
        { outcome: "modify", status: "pending", note: "reconfirm" },
      ),
    ).toBe("reconfirm");
  });

  it("reads the re-confirmed material edit as an edit, not a plain approval", () => {
    // The second reply is a plain approve, but the proposal already carries the user's change.
    expect(
      reflectionKey(
        { status: "pending", edited: true },
        { outcome: "approve", status: "consumed", note: "" },
      ),
    ).toBe("approvedWithEdits");
  });

  it("still says nothing about an untouched pending approval", () => {
    expect(
      reflectionKey({ status: "pending", edited: false }, null),
    ).toBeNull();
  });

  it("says the approved action ran and why the task waits while it is paused", () => {
    // D-ORCH-11-18-d (2): the decision is carried out; only the next leg waits.
    const { getByText } = renderCard({
      outcome: "approve",
      status: "consumed",
      note: "held_paused",
    });
    expect(getByText("Approved.")).toBeTruthy();
    expect(
      getByText(
        "The task is paused, so it carries on from here when you resume it.",
      ),
    ).toBeTruthy();
  });

  it("points a held approval at the cap to Raise cap", () => {
    const { getByText } = renderCard({
      outcome: "deny",
      status: "denied",
      note: "held_at_cap",
    });
    expect(getByText("Denied.")).toBeTruthy();
    expect(
      getByText(
        "The task has used its budget, so it carries on from here when you raise the cap with Raise cap on the task page.",
      ),
    ).toBeTruthy();
  });

  it("says plainly when the task could not be set to carry on", () => {
    const { getByText } = renderCard({
      outcome: "approve",
      status: "consumed",
      note: "hold_failed",
    });
    expect(
      getByText(
        "The task could not be set to carry on by itself. Pick it up from the task page when you want it to continue.",
      ),
    ).toBeTruthy();
  });

  it("says the task carries on once background work runs again (R9-358)", () => {
    const { getByText } = renderCard({
      outcome: "approve",
      status: "consumed",
      note: "held_no_worker",
    });
    expect(getByText("Approved.")).toBeTruthy();
    expect(
      getByText(
        "The action is done, and the task will carry on once background work is running again.",
      ),
    ).toBeTruthy();
  });

  it("does not call a declined action done when no worker runs (R9-363)", () => {
    const { getByText } = renderCard({
      outcome: "deny",
      status: "denied",
      note: "declined_no_worker",
    });
    expect(getByText("Denied.")).toBeTruthy();
    expect(
      getByText(
        "Your answer is saved, and the task will carry on once background work is running again.",
      ),
    ).toBeTruthy();
  });

  it("adds nothing for an approval whose task carried straight on", () => {
    const { container } = renderCard({
      outcome: "approve",
      status: "consumed",
      note: "",
    });
    expect(container.querySelector('[data-slot="approval-held"]')).toBeNull();
  });
});
