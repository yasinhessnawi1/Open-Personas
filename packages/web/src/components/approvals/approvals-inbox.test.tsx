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
 *
 * R9-431: nor may a card show the old recipient beside an Approve that runs the new one.
 */
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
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
const taskSignal = vi.hoisted(() => ({ fire: () => {} }));
const toast = vi.hoisted(() => ({
  info: vi.fn(),
  success: vi.fn(),
  error: vi.fn(),
}));

vi.mock("@/auth", () => ({ useAuth: () => auth }));
vi.mock("@/lib/api/approvals-client", () => api);
vi.mock("@/components/patterns/toast", () => ({ useToast: () => toast }));
vi.mock("@/lib/task-signal", () => ({
  useTaskSignal: (reload: () => void) => {
    taskSignal.fire = reload;
  },
}));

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
    version: 1,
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

  it("shows the new version when the action was edited in another tab (R9-405)", async () => {
    api.fetchApprovals.mockResolvedValue([approval()]);
    api.fetchHandledApprovals.mockResolvedValue([]);
    api.decideApproval.mockResolvedValue({
      outcome: null,
      executed: false,
      note: "changed",
      status: "pending",
    });
    api.getApproval.mockResolvedValue(
      approval({ arguments: { to: "eve@example.com" }, version: 2 }),
    );

    renderInbox();
    fireEvent.click(await screen.findByText("Review the request"));
    fireEvent.click(screen.getByText("Approve"));

    await waitFor(() =>
      expect(screen.getByText("eve@example.com")).toBeTruthy(),
    );
    expect(screen.getByText(/nothing was done/)).toBeTruthy();
    expect(api.decideApproval.mock.calls[0][2]).toEqual({
      decision: "approve",
      version: 1,
    });

    // The card is still open, and a second yes is about the version it shows now.
    fireEvent.click(screen.getByText("Approve"));
    await waitFor(() =>
      expect(api.decideApproval.mock.calls[1]?.[2]).toEqual({
        decision: "approve",
        version: 2,
      }),
    );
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

  /** Open the one request, change it and send it off. */
  async function approveChanged(from: string, to: string) {
    const waiting = { to: "bjorn@example.com", body: "Hi" };
    api.fetchApprovals.mockResolvedValue([approval({ arguments: waiting })]);
    api.fetchHandledApprovals.mockResolvedValue([]);
    renderInbox();
    fireEvent.click(await screen.findByText("Review the request"));
    fireEvent.click(screen.getByText("Change"));
    fireEvent.change(screen.getByDisplayValue(from), { target: { value: to } });
    fireEvent.click(screen.getByText("Approve with my changes"));
  }
  /** What the record holds after the recipient was changed. */
  const TO_KARI = approval({
    arguments: { to: "kari@example.com", body: "Hi" },
    edited: true,
    version: 2,
  });

  /** What the server answers to a card that was edited in another tab meanwhile. */
  const CHANGED = {
    outcome: null,
    executed: false,
    note: "changed",
    status: "pending",
  };

  it("shows the other tab's version, not the edits it refused (R9-405)", async () => {
    api.decideApproval.mockResolvedValue(CHANGED);
    api.getApproval.mockResolvedValue(TO_KARI);
    await approveChanged("Hi", "Dear landlord");

    expect(await screen.findByText(/so nothing was done/)).toBeTruthy();
    expect(document.body.textContent).toContain("kari@example.com");
    expect(document.body.textContent).not.toContain("bjorn@example.com");
    // The draft was about the old version, so it is closed. Nothing is called approved.
    expect(screen.queryByDisplayValue("Dear landlord")).toBeNull();
    expect(screen.queryByText(/^Approved/)).toBeNull();
    expect(screen.queryByText("Already handled.")).toBeNull();
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
  });

  it("takes no answer while the other tab's version cannot be read (R9-405)", async () => {
    api.decideApproval.mockImplementation(async () => {
      api.fetchApprovals.mockRejectedValue(new Error("down"));
      return CHANGED;
    });
    api.getApproval.mockRejectedValue(new Error("down"));
    await approveTheOneThatWaits();

    await waitFor(() => expect(toast.error).toHaveBeenCalledOnce());
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();

    api.fetchApprovals.mockResolvedValue([TO_KARI]);
    await act(async () => taskSignal.fire());
    expect(document.body.textContent).toContain("kari@example.com");
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
  });

  it("says that a reworded action went out with the edits (R9-431)", async () => {
    // What the server answers when only the wording changed: it ran, there and then.
    api.decideApproval.mockResolvedValue({
      outcome: "approve",
      executed: true,
      note: "",
      status: "consumed",
    });
    await approveChanged("Hi", "Dear landlord");

    expect(await screen.findByText("Approved with your edits.")).toBeTruthy();
    expect(api.decideApproval).toHaveBeenCalledWith("test-token", "p1", {
      decision: "modify",
      edited_arguments: { to: "bjorn@example.com", body: "Dear landlord" },
      version: 1,
    });
  });

  it("does not claim the edits when another answer was first (R9-431)", async () => {
    api.decideApproval.mockResolvedValue({
      outcome: "approve",
      executed: false,
      note: "race_lost",
      status: "consumed",
    });
    await approveChanged("Hi", "Dear landlord");

    expect(await screen.findByText("Approved.")).toBeTruthy();
    expect(screen.queryByText("Approved with your edits.")).toBeNull();
  });

  it("shows the changed recipient when the answer to the change got lost (R9-431)", async () => {
    api.decideApproval.mockRejectedValue(new Error("the connection dropped"));
    api.getApproval.mockResolvedValue(TO_KARI);
    await approveChanged("bjorn@example.com", "kari@example.com");

    expect(
      await screen.findByText("Updated. Please confirm the change again."),
    ).toBeTruthy();
    expect(document.body.textContent).not.toContain("bjorn@example.com");
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("shows the changed recipient when it could not be read at first (R9-431)", async () => {
    api.decideApproval.mockImplementation(async () => {
      api.fetchApprovals.mockResolvedValue([TO_KARI]);
      return {
        outcome: "modify",
        executed: false,
        note: "reconfirm",
        status: "pending",
      };
    });
    api.getApproval.mockRejectedValue(new Error("down"));
    await approveChanged("bjorn@example.com", "kari@example.com");

    await waitFor(() =>
      expect(document.body.textContent).toContain("kari@example.com"),
    );
    expect(document.body.textContent).not.toContain("bjorn@example.com");
    expect(
      await screen.findByText("Updated. Please confirm the change again."),
    ).toBeTruthy();
  });

  it("takes no answer while the record cannot be read, until a read works (R9-431)", async () => {
    api.decideApproval.mockRejectedValue(new Error("the connection dropped"));
    api.getApproval.mockRejectedValue(new Error("and it stayed down"));
    await approveTheOneThatWaits();

    expect(
      await screen.findByText(
        "Couldn't tell whether that went through. Reload the page to check.",
      ),
    ).toBeTruthy();
    await waitFor(() => expect(api.getApproval).toHaveBeenCalledOnce());
    for (const name of ["Approve", "Change", "Deny"])
      expect(screen.getByRole("button", { name })).toBeDisabled();

    api.fetchApprovals.mockResolvedValue([TO_KARI]);
    await act(async () => taskSignal.fire());
    expect(document.body.textContent).toContain("kari@example.com");
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
  });

  it("keeps the edits open when they did not go through (R9-431)", async () => {
    api.decideApproval.mockRejectedValue(new Error("the server was down"));
    const waiting = { to: "bjorn@example.com", body: "Hi" };
    api.getApproval.mockResolvedValue(approval({ arguments: waiting }));
    await approveChanged("Hi", "Dear landlord");

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledExactlyOnceWith(
        "That didn't go through. Try again in a moment.",
      ),
    );
    expect(screen.getByDisplayValue("Dear landlord")).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Approve with my changes" }),
    ).toBeEnabled();
  });

  it("keeps the other requests when reading them again fails (R9-431)", async () => {
    api.fetchApprovals.mockResolvedValue([
      approval(),
      approval({ proposal_id: "p2" }),
    ]);
    api.fetchHandledApprovals.mockResolvedValue([]);
    api.decideApproval.mockImplementation(async () => {
      api.fetchApprovals.mockRejectedValue(new Error("down"));
      api.fetchHandledApprovals.mockRejectedValue(new Error("down"));
      return {
        outcome: "approve",
        executed: true,
        note: "",
        status: "consumed",
      };
    });
    renderInbox();
    const [first] = await screen.findAllByText("Review the request");
    fireEvent.click(first);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Couldn't load your approvals. Try again in a moment.",
      ),
    );
    expect(screen.getByText("Approved.")).toBeTruthy();
    // The one that was not opened still waits.
    expect(screen.getByText("Review the request")).toBeTruthy();
  });

  it("does not offer the old recipient when the changed one cannot be read (R9-431)", async () => {
    api.decideApproval.mockImplementation(async () => {
      api.fetchApprovals.mockRejectedValue(new Error("down"));
      return {
        outcome: "modify",
        executed: false,
        note: "reconfirm",
        status: "pending",
      };
    });
    api.getApproval.mockRejectedValue(new Error("down"));
    await approveChanged("bjorn@example.com", "kari@example.com");

    await waitFor(() => expect(toast.error).toHaveBeenCalledOnce());
    expect(
      await screen.findByRole("button", { name: "Approve" }),
    ).toBeDisabled();

    api.fetchApprovals.mockResolvedValue([TO_KARI]);
    await act(async () => taskSignal.fire());
    expect(document.body.textContent).toContain("kari@example.com");
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
  });

  it("says plainly Approved when nothing was changed after all (R9-431)", async () => {
    api.decideApproval.mockResolvedValue({
      outcome: "approve",
      executed: true,
      note: "",
      status: "consumed",
    });
    await approveChanged("Hi", "Hi");

    expect(await screen.findByText("Approved.")).toBeTruthy();
    expect(screen.queryByText("Approved with your edits.")).toBeNull();
    // Still sent as it stands on screen, so the server can compare it.
    expect(api.decideApproval).toHaveBeenCalledWith("test-token", "p1", {
      decision: "modify",
      edited_arguments: { to: "bjorn@example.com", body: "Hi" },
      version: 1,
    });
  });

  it("never says that nothing is waiting when it could not look (R9-431)", async () => {
    api.fetchApprovals.mockRejectedValueOnce(new Error("down"));
    api.fetchHandledApprovals.mockResolvedValue([]);
    renderInbox();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load your approvals",
    );
    expect(screen.queryByText("Nothing waiting on you")).toBeNull();

    api.fetchApprovals.mockResolvedValue([approval()]);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Review the request")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  /** A list read that began before the answer and has not come back yet. */
  function slowListRead() {
    let land: (list: ApprovalOut[]) => void = () => {};
    api.fetchApprovals.mockReturnValueOnce(
      new Promise<ApprovalOut[]>((resolve) => {
        land = resolve;
      }),
    );
    taskSignal.fire();
    const old = { to: "bjorn@example.com", body: "Hi" };
    return () => act(async () => land([approval({ arguments: old })]));
  }

  it("does not bring back the old recipient with a list from before the change (R9-431)", async () => {
    let land = async () => {};
    api.decideApproval.mockImplementation(async () => {
      land = slowListRead();
      return {
        outcome: "modify",
        executed: false,
        note: "reconfirm",
        status: "pending",
      };
    });
    api.getApproval.mockResolvedValue(TO_KARI);
    await approveChanged("bjorn@example.com", "kari@example.com");
    await waitFor(() =>
      expect(document.body.textContent).toContain("kari@example.com"),
    );

    api.fetchApprovals.mockResolvedValue([TO_KARI]);
    await land();
    expect(document.body.textContent).toContain("kari@example.com");
    expect(document.body.textContent).not.toContain("bjorn@example.com");
  });

  it("keeps the card locked when a list from before the lost answer lands (R9-431)", async () => {
    let land = async () => {};
    api.decideApproval.mockImplementation(async () => {
      land = slowListRead();
      throw new Error("the connection dropped");
    });
    api.getApproval.mockRejectedValue(new Error("and it stayed down"));
    await approveTheOneThatWaits();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Change" })).toBeDisabled(),
    );
    await screen.findByText(
      "Couldn't tell whether that went through. Reload the page to check.",
    );

    api.fetchApprovals.mockRejectedValue(new Error("down"));
    await land();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
  });

  it("shows the newest list when an older one lands after it (R9-431)", async () => {
    api.fetchApprovals.mockResolvedValue([approval()]);
    api.fetchHandledApprovals.mockResolvedValue([]);
    renderInbox();
    await screen.findByText("Review the request");
    const land = slowListRead();
    await act(async () => {}); // the slow read has asked by now
    api.fetchApprovals.mockResolvedValue([]);
    await act(async () => taskSignal.fire());
    expect(screen.getByText("Nothing waiting on you")).toBeTruthy();

    await land();
    expect(screen.queryByText("Review the request")).toBeNull();
  });
});
