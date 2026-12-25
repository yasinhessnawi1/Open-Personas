/**
 * Spec A6 (W5) — <Review> tests: the five-test calm rubric, made concrete.
 *
 * - **Waiting-first** — sections render in the fixed priority order (waiting → stuck → done →
 *   initiatives).
 * - **Loud only where it informs** — only the stuck section renders the red-rail card.
 * - **Under a minute** — an over-cap section shows an honest "+N more", not a wall.
 * - **Truthful state** — an empty digest reads "a quiet night"; A7 provenance renders when present.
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
import type { MorningDigest } from "@/lib/api/review-client";
import { emitTaskSignal } from "@/lib/task-signal";

import { Review } from "./review";

const api = vi.hoisted(() => ({ fetchReview: vi.fn() }));
const auth = vi.hoisted(() => ({
  getToken: () => Promise.resolve("test-token"),
}));

const tasks = vi.hoisted(() => ({
  pickupTask: vi.fn(),
  replyToTask: vi.fn(),
  cancelTask: vi.fn(),
  retryTask: vi.fn(),
}));

vi.mock("@/auth", () => ({ useAuth: () => ({ getToken: auth.getToken }) }));
vi.mock("@/lib/api/review-client", () => ({ fetchReview: api.fetchReview }));
vi.mock("@/lib/api/tasks-client", () => tasks);
vi.mock("@/components/patterns/toast", () => ({
  useToast: () => ({ info: vi.fn(), success: vi.fn(), error: vi.fn() }),
}));
vi.mock("@/lib/hooks/use-sidebar-refresh", () => ({
  useSidebarRefresh: () => vi.fn(),
}));

function digest(overrides: Partial<MorningDigest> = {}): MorningDigest {
  return {
    generated_at: "2026-07-07T07:00:00Z",
    sections: [],
    upcoming: [],
    total_spent_micros: 0,
    persona_names: { kai: "Kai", iris: "Iris" },
    ...overrides,
  };
}

function item(over: Partial<MorningDigest["sections"][0]["items"][0]> = {}) {
  return {
    persona_id: "kai",
    title: "the thing",
    detail: "",
    ref: null,
    ran_because: null,
    actions: [],
    reason: null,
    ...over,
  };
}

function renderReview() {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <Review />
    </NextIntlClientProvider>,
  );
}

beforeEach(() => vi.clearAllMocks());

describe("Review", () => {
  it("renders sections waiting-first and makes only stuck loud", async () => {
    api.fetchReview.mockResolvedValue(
      digest({
        sections: [
          {
            kind: "waiting",
            items: [item({ title: "approve the email" })],
            overflow: 0,
          },
          {
            kind: "stuck",
            items: [
              item({ title: "book dentist", detail: "needs your login" }),
            ],
            overflow: 0,
          },
          {
            kind: "done",
            items: [item({ title: "filed receipts" })],
            overflow: 3,
          },
          {
            kind: "initiatives",
            items: [item({ title: "noticed a renewal" })],
            overflow: 0,
          },
        ],
      }),
    );
    renderReview();

    await screen.findByText("approve the email");
    const kinds = Array.from(
      document.querySelectorAll("[data-slot='review-section']"),
    ).map((el) => el.getAttribute("data-kind"));
    expect(kinds).toEqual(["waiting", "stuck", "done", "initiatives"]); // waiting-first

    // loud only where it informs: exactly one red-rail card, in the stuck section.
    expect(
      document.querySelectorAll("[data-slot='review-stuck']"),
    ).toHaveLength(1);
    expect(screen.getByText("needs your login")).toBeInTheDocument();
    // under a minute: the over-cap done section is honest about the remainder.
    expect(screen.getByText("+3 more")).toBeInTheDocument();
  });

  it("reads 'a quiet night' when nothing happened (truthful state)", async () => {
    api.fetchReview.mockResolvedValue(digest());
    renderReview();
    expect(await screen.findByText("A quiet night")).toBeInTheDocument();
  });

  it("deep-links a stuck item to its own task (DigestItem.ref, criterion-10)", async () => {
    api.fetchReview.mockResolvedValue(
      digest({
        sections: [
          {
            kind: "stuck",
            items: [
              item({
                title: "book dentist",
                ref: { kind: "task", id: "t_stuck" },
              }),
            ],
            overflow: 0,
          },
        ],
      }),
    );
    renderReview();
    const link = await screen.findByRole("link", { name: /resolve/i });
    expect(link.getAttribute("href")).toBe("/activity/tasks/t_stuck");
  });

  it("refetches the durable digest on a task.updated signal (W8, refetch-not-trust)", async () => {
    api.fetchReview.mockResolvedValue(digest());
    renderReview();
    await screen.findByText("A quiet night");
    expect(api.fetchReview).toHaveBeenCalledTimes(1);
    act(() => emitTaskSignal({ id: "s1", taskId: "t1" }));
    await waitFor(() => expect(api.fetchReview).toHaveBeenCalledTimes(2));
  });

  it("renders the A6-R-1 dateline: worded needs-you count incl. overflow, workers, spend (R11-B2)", async () => {
    api.fetchReview.mockResolvedValue(
      digest({
        total_spent_micros: 6_400, // $0.64
        sections: [
          {
            kind: "waiting",
            items: [item({ persona_id: "kai" })],
            overflow: 1, // honest: the "+1 more" still needs you
          },
          {
            kind: "stuck",
            items: [item({ persona_id: "iris", title: "stuck thing" })],
            overflow: 0,
          },
          {
            kind: "done",
            items: [item({ persona_id: "kai", title: "done thing" })],
            overflow: 0,
          },
        ],
      }),
    );
    renderReview();
    const dateline = await waitFor(() => {
      const el = document.querySelector("[data-slot='review-dateline']");
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    // 1 waiting + 1 waiting-overflow + 1 stuck = Three things, worded + accent em.
    expect(dateline.querySelector("em")?.textContent).toBe("Three things");
    expect(dateline.textContent).toContain("need you.");
    // 2 distinct personas across sections; spend rendered in USD.
    expect(dateline.textContent).toContain("2 personas worked overnight");
    expect(dateline.textContent).toContain("$0.64 spent");
  });

  it("reads 'Nothing needs you.' on a quiet digest — no fabricated segments", async () => {
    api.fetchReview.mockResolvedValue(digest());
    renderReview();
    const dateline = await waitFor(() => {
      const el = document.querySelector("[data-slot='review-dateline']");
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    expect(dateline.textContent).toContain("Nothing needs you.");
    expect(dateline.textContent).not.toContain("worked overnight");
    expect(dateline.textContent).not.toContain("spent");
  });

  it("renders A7 'ran because' provenance when present (the W8 wiring target)", async () => {
    api.fetchReview.mockResolvedValue(
      digest({
        sections: [
          {
            kind: "done",
            items: [
              item({
                title: "sent the reminder",
                ran_because: "ran because: your invoice fell due",
              }),
            ],
            overflow: 0,
          },
        ],
      }),
    );
    renderReview();
    expect(
      await screen.findByText("ran because: your invoice fell due"),
    ).toBeInTheDocument();
  });
});

// --- Spec W1 (T7): the line acts where it is read ------------------------------------------

describe("attention actions (Spec W1, T7)", () => {
  it("renders the verbs the item offers on a waiting line, and acts on that task", async () => {
    api.fetchReview.mockResolvedValue(
      digest({
        sections: [
          {
            kind: "waiting",
            items: [
              item({
                title: "which day suits you?",
                ref: { kind: "task", id: "task_7" },
                actions: ["reply", "pickup", "cancel"],
                reason: "question",
              }),
            ],
            overflow: 0,
          },
        ],
      }),
    );
    tasks.pickupTask.mockResolvedValue({
      task_id: "task_7",
      status: "progressing",
      paused: false,
      changed: true,
      owner_autonomy_paused: false,
      note: "",
    });
    renderReview();
    await screen.findByText("which day suits you?");

    const bar = document.querySelector('[data-slot="attention-actions"]');
    expect(bar).toBeTruthy();
    expect(screen.getByText("Pick up")).toBeTruthy();
    expect(screen.getByText("Reply")).toBeTruthy();

    // The digest is re-read after the verb acts: the list and the badge move together.
    api.fetchReview.mockClear();
    await act(async () => {
      (document.querySelector('[data-verb="pickup"]') as HTMLElement).click();
    });
    await waitFor(() => expect(tasks.pickupTask).toHaveBeenCalledOnce());
    expect(tasks.pickupTask).toHaveBeenCalledWith("test-token", "task_7");
    await waitFor(() => expect(api.fetchReview).toHaveBeenCalled());
  });

  it.each(["waiting", "stuck"] as const)(
    "a refused answer never moves to the next %s task of the same persona",
    async (kind) => {
      const task = (id: string, title: string) =>
        item({ title, ref: { kind: "task", id }, actions: ["reply"] });
      const contract = task("task_contract", "Who gets the contract?");
      const list = (items: (typeof contract)[]) =>
        digest({ sections: [{ kind, items, overflow: 0 }] });
      api.fetchReview
        .mockResolvedValue(list([contract]))
        .mockResolvedValueOnce(
          list([task("task_dentist", "Which dentist?"), contract]),
        );
      tasks.replyToTask.mockResolvedValue({
        changed: false,
        note: "This task has already finished.",
      });
      renderReview();
      await screen.findByText("Which dentist?");

      fireEvent.click(screen.getAllByRole("button", { name: "Reply" })[0]);
      fireEvent.change(screen.getByRole("textbox"), {
        target: { value: "Dr Berg, on Tuesday" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));

      await waitFor(() =>
        expect(screen.queryByText("Which dentist?")).toBeNull(),
      );
      expect(screen.getByText("Who gets the contract?")).toBeInTheDocument();
      expect(screen.queryByRole("textbox")).toBeNull();
    },
  );

  it("keeps an approval line as a link into the inbox, where the proposal is visible", async () => {
    api.fetchReview.mockResolvedValue(
      digest({
        sections: [
          {
            kind: "waiting",
            items: [
              item({
                title: "send the deposit email",
                ref: { kind: "approval", id: "p1" },
                actions: ["approve", "decline"],
                reason: "approval",
              }),
            ],
            overflow: 0,
          },
        ],
      }),
    );
    renderReview();
    await screen.findByText("send the deposit email");
    expect(
      document.querySelector('[data-slot="attention-actions"]'),
    ).toBeNull();
    const link = screen.getByText("Review in Approvals").closest("a");
    expect(link?.getAttribute("href")).toBe("/activity/approvals?id=p1");
  });

  it("offers Try again on a failed line and starts a fresh task", async () => {
    api.fetchReview.mockResolvedValue(
      digest({
        sections: [
          {
            kind: "stuck",
            items: [
              item({
                title: "renew the parking permit",
                ref: { kind: "task", id: "task_9" },
                actions: ["retry"],
                reason: "stuck",
              }),
            ],
            overflow: 0,
          },
        ],
      }),
    );
    tasks.retryTask.mockResolvedValue({
      task_id: "task_9",
      status: "failed",
      paused: false,
      changed: true,
      owner_autonomy_paused: false,
      note: "",
      successor_task_id: "task_10",
    });
    renderReview();
    await screen.findByText("renew the parking permit");
    await act(async () => {
      (document.querySelector('[data-verb="retry"]') as HTMLElement).click();
    });
    await waitFor(() => expect(tasks.retryTask).toHaveBeenCalledOnce());
    expect(tasks.retryTask).toHaveBeenCalledWith("test-token", "task_9");
  });
});
