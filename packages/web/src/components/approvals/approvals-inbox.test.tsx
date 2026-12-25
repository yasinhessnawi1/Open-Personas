/**
 * The inbox's reopened half (part1 F10).
 *
 * A decision used to leave nothing behind that a fresh page could read: the pending list drops
 * a proposal the moment it is answered, so "Approved with your edits" lived exactly as long as
 * the tab that showed it. These tests load the component cold, with only what the server would
 * hand it, and ask what it says.
 *
 * R9-417: an answer whose request failed. The connection can drop after the action ran, so
 * the inbox asks the record before it says that anything did not go through.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";

import messages from "@/i18n/messages/en.json";
import type { ApprovalOut } from "@/lib/api/approvals-client";

import { ApprovalsInbox } from "./approvals-inbox";

const api = vi.hoisted(() => ({
  fetchApprovals: vi.fn(),
  fetchHandledApprovals: vi.fn(),
  decideApproval: vi.fn(),
  getApproval: vi.fn(),
}));
// One of each for the whole test: the list is read again whenever either of them changes.
const auth = vi.hoisted(() => ({
  getToken: () => Promise.resolve("test-token"),
}));
const toast = vi.hoisted(() => ({
  info: vi.fn(),
  success: vi.fn(),
  error: vi.fn(),
}));

vi.mock("@/auth", () => ({ useAuth: () => auth }));
vi.mock("@/lib/api/approvals-client", () => api);
vi.mock("@/components/patterns/toast", () => ({ useToast: () => toast }));
vi.mock("@/lib/task-signal", () => ({ useTaskSignal: () => {} }));

function approval(over: Partial<ApprovalOut> = {}): ApprovalOut {
  return {
    proposal_id: "p1",
    task_id: "t1",
    persona_id: "kai",
    tool_name: "send_email",
    arguments: { to: "bjorn@example.com" },
    description: "Reply to the landlord about the deposit",
    categories: ["communicate_as_user"],
    created_at: new Date().toISOString(),
    expires_at: new Date(Date.now() + 2 * 86_400_000).toISOString(),
    status: "pending",
    edited: false,
    ...over,
  };
}

function renderInbox() {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <ApprovalsInbox personaNames={{ kai: "Kai" }} />
    </NextIntlClientProvider>,
  );
}

describe("ApprovalsInbox", () => {
  beforeEach(() => {
    api.fetchApprovals.mockReset();
    api.fetchHandledApprovals.mockReset();
    api.decideApproval.mockReset();
    api.getApproval.mockReset();
    toast.error.mockReset();
  });

  it("shows what the record says about an edited approval on a fresh load", async () => {
    api.fetchApprovals.mockResolvedValue([]);
    api.fetchHandledApprovals.mockResolvedValue([
      approval({ status: "consumed", edited: true }),
    ]);

    renderInbox();

    await waitFor(() =>
      expect(screen.getByText("Approved with your edits.")).toBeTruthy(),
    );
    expect(screen.getByText("Recently handled")).toBeTruthy();
    // Nothing is waiting, so the empty state still speaks for the pending half.
    expect(screen.getByText("Nothing waiting on you")).toBeTruthy();
  });

  it("does not repeat a proposal that is in both halves", async () => {
    api.fetchApprovals.mockResolvedValue([approval()]);
    api.fetchHandledApprovals.mockResolvedValue([approval()]);

    renderInbox();

    await waitFor(() =>
      expect(
        screen.getAllByText("Reply to the landlord about the deposit"),
      ).toHaveLength(1),
    );
    expect(screen.queryByText("Recently handled")).toBeNull();
  });

  it("says nothing about a history that is empty", async () => {
    api.fetchApprovals.mockResolvedValue([]);
    api.fetchHandledApprovals.mockResolvedValue([]);

    renderInbox();

    await waitFor(() =>
      expect(screen.getByText("Nothing waiting on you")).toBeTruthy(),
    );
    expect(screen.queryByText("Recently handled")).toBeNull();
  });

  /** One approval is waiting and the person presses Approve. */
  async function approveTheOneThatWaits() {
    api.fetchApprovals.mockResolvedValue([approval()]);
    api.fetchHandledApprovals.mockResolvedValue([]);
    renderInbox();
    fireEvent.click(
      await screen.findByRole("button", { name: "Review the request" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  }

  it("says Approved when the answer got lost but the record has it", async () => {
    api.decideApproval.mockRejectedValue(new Error("the connection dropped"));
    api.getApproval.mockResolvedValue(approval({ status: "consumed" }));

    await approveTheOneThatWaits();

    expect(await screen.findByText("Approved.")).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Review the request" }),
    ).toBeNull();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("says it didn't go through only when the record still waits", async () => {
    api.decideApproval.mockRejectedValue(new Error("the server was down"));
    api.getApproval.mockResolvedValue(approval());

    await approveTheOneThatWaits();

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledExactlyOnceWith(
        "That didn't go through. Try again in a moment.",
      ),
    );
    expect(screen.getByRole("button", { name: "Approve" })).toBeTruthy();
  });

  it("says it cannot tell when the record cannot be read either", async () => {
    api.decideApproval.mockRejectedValue(new Error("the connection dropped"));
    api.getApproval.mockRejectedValue(new Error("and it stayed down"));

    await approveTheOneThatWaits();

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledExactlyOnceWith(
        "Couldn't tell whether that went through. Reload the page to check.",
      ),
    );
  });

  it("never calls an answer that arrived a failed one", async () => {
    api.decideApproval.mockImplementation(async () => {
      // Everything the page reads after the answer fails.
      api.fetchApprovals.mockRejectedValue(new Error("down"));
      api.fetchHandledApprovals.mockRejectedValue(new Error("down"));
      return {
        outcome: "approve",
        executed: true,
        note: "",
        status: "consumed",
      };
    });

    await approveTheOneThatWaits();

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledExactlyOnceWith(
        "Couldn't load your approvals. Try again in a moment.",
      ),
    );
  });
});
