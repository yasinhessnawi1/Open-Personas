/**
 * Spec R11 (B2) — <NewTaskDialog> tests: the kit's "Hand a task to a persona"
 * dialog. Two real doors: Start now (the /runs dispatch action) and Schedule
 * for later (the A10 one-door with intent:"task" — the goal rides verbatim).
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { Component, type ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import messages from "@/i18n/messages/en.json";

import { NewTaskCta, NewTaskDialog } from "./new-task-dialog";

const push = vi.hoisted(() => vi.fn());
const createSchedule = vi.hoisted(() =>
  vi.fn().mockResolvedValue({ task_id: "t_new", schedule_id: "s_new" }),
);

vi.mock("@/auth", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));
vi.mock("next/navigation", async (importOriginal) => ({
  ...(await importOriginal<typeof import("next/navigation")>()),
  useRouter: () => ({ push }),
}));
vi.mock("@/lib/api/schedule-client", () => ({ createSchedule }));
// The saved zone is not the one any test machine runs in.
vi.mock("@/lib/api/use-api", () => {
  const api = {
    GET: async () => ({
      data: { id: "u1", timezone: "Asia/Tokyo" },
      response: new Response(null, { status: 200 }),
    }),
  };
  return { useApi: () => api };
});

const PERSONAS = [
  { id: "kai", name: "Kai" },
  { id: "iris", name: "Iris" },
];

function renderDialog(action = vi.fn()) {
  render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <NewTaskDialog personas={PERSONAS} action={action} />
    </NextIntlClientProvider>,
  );
  return action;
}

async function fillGoalAndPersona(personaName = "Kai") {
  fireEvent.change(screen.getByLabelText("What should get done?"), {
    target: { value: "Summarise the papers" },
  });
  // R11-B3: the shared persona picker replaced the select — open + pick.
  fireEvent.click(screen.getByLabelText("Who runs it?"));
  fireEvent.click(
    await screen.findByRole("menuitem", { name: new RegExp(personaName) }),
  );
}

beforeEach(() => {
  push.mockClear();
  createSchedule.mockClear();
});

describe("NewTaskDialog (R11-B2)", () => {
  it("opens from the trigger and gates Start now until goal + persona are set", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: /new task/i }));
    expect(
      screen.getByRole("heading", { name: "Hand a task to a persona" }),
    ).toBeInTheDocument();

    const start = screen.getByRole("button", { name: /start now/i });
    expect(start).toBeDisabled();

    fireEvent.change(screen.getByLabelText("What should get done?"), {
      target: { value: "Summarise the papers" },
    });
    expect(start).toBeDisabled(); // still no executor

    fireEvent.click(screen.getByLabelText("Who runs it?"));
    fireEvent.click(await screen.findByRole("menuitem", { name: /Kai/ }));
    expect(start).toBeEnabled();
  });

  it("shows why a task for later was refused and keeps the goal (R9-476)", async () => {
    createSchedule.mockRejectedValueOnce(
      Object.assign(new Error("Background work needs a Postgres database."), {
        code: "background_work_unavailable",
      }),
    );
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: /new task/i }));
    await fillGoalAndPersona("Kai");
    fireEvent.change(screen.getByLabelText("When (optional)"), {
      target: { value: "2027-01-05T09:30" },
    });
    const later = screen.getByRole("button", { name: /schedule for later/i });
    await waitFor(() => expect(later).toBeEnabled());
    fireEvent.click(later);
    expect(
      await screen.findByText("Background work needs a Postgres database."),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("What should get done?")).toHaveValue(
      "Summarise the papers",
    );
  });

  it("previews the hand-off in plain words once ready (kit preview line)", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: /new task/i }));
    await fillGoalAndPersona("Iris");
    const preview = screen.getByText(
      (_, el) =>
        el?.tagName === "P" &&
        /will work toward this in the background/i.test(el.textContent ?? ""),
    );
    expect(preview.querySelector("b")?.textContent).toBe("Iris");
  });

  it("schedules for later through the A10 door with intent:'task' (kit footer leg)", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: /new task/i }));
    await fillGoalAndPersona("Kai");

    // a future instant flips the action to Schedule for later
    fireEvent.change(screen.getByLabelText("When (optional)"), {
      target: { value: "2027-01-05T09:30" },
    });
    const scheduleBtn = screen.getByRole("button", {
      name: /schedule for later/i,
    });
    await waitFor(() => expect(scheduleBtn).toBeEnabled());
    expect(screen.queryByRole("button", { name: /start now/i })).toBeNull();

    expect(
      screen.getByText(
        "Leave empty to start right away. Times are in Asia/Tokyo.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        (_, el) =>
          el?.tagName === "P" && /on Tue.*09:30/.test(el.textContent ?? ""),
      ),
    ).toBeInTheDocument();

    fireEvent.click(scheduleBtn);
    await waitFor(() => expect(createSchedule).toHaveBeenCalledTimes(1));
    const [, body] = createSchedule.mock.calls[0];
    expect(body.intent).toBe("task");
    expect(body.subject).toBe("Summarise the papers");
    expect(body.persona_id).toBe("kai");
    expect(body.pattern).toBeNull();
    // R9-422: the saved zone, which the form names, and not the browser's.
    expect(body.timezone).toBe("Asia/Tokyo");
    expect(body.one_time_at).toBe("2027-01-05T00:30:00.000Z");
    await waitFor(() =>
      expect(push).toHaveBeenCalledWith("/activity/tasks/t_new"),
    );
  });

  async function startNowWith(action: ReturnType<typeof renderDialog>) {
    renderDialog(action);
    fireEvent.click(screen.getByRole("button", { name: /new task/i }));
    await fillGoalAndPersona("Kai");
    fireEvent.click(screen.getByRole("button", { name: /start now/i }));
  }

  it("shows why a task could not start and keeps the goal (R9-363)", async () => {
    await startNowWith(
      vi.fn().mockResolvedValue({ message: "Background work can't run now." }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /^Background work can't run now\.$/,
    );
    expect(screen.getByLabelText("What should get done?")).toHaveValue(
      "Summarise the papers",
    );
  });

  it("says when the credits have run out, with the way to billing beside the kept goal (R9-430)", async () => {
    await startNowWith(
      vi.fn().mockResolvedValue({
        message: "You're out of credits.",
        see: "billing",
      }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "You're out of credits.",
    );
    const billing = screen.getByRole("link", { name: /open billing/i });
    expect(billing).toHaveAttribute("href", "/settings/billing");
    // In a new tab: following it in this one would throw the goal away.
    expect(billing).toHaveAttribute("target", "_blank");
    expect(screen.getByLabelText("What should get done?")).toHaveValue(
      "Summarise the papers",
    );
  });

  it("keeps the goal when the call itself breaks (R9-430)", async () => {
    await startNowWith(
      vi.fn().mockRejectedValue(new TypeError("Failed to fetch")),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      messages.tasks.dispatchUnknown,
    );
    // Looking whether the task is there must not cost the goal either.
    const tasks = screen.getByRole("link", { name: messages.refusal.tasks });
    expect(tasks).toHaveAttribute("href", "/activity/tasks");
    expect(tasks).toHaveAttribute("target", "_blank");
    expect(screen.getByLabelText("What should get done?")).toHaveValue(
      "Summarise the papers",
    );
  });

  it("does not report a started task as a failure: its redirect goes on to Next", async () => {
    let passedOn: unknown = null;
    class NextBoundary extends Component<{ children: ReactNode }> {
      state = { gone: false };
      static getDerivedStateFromError() {
        return { gone: true };
      }
      componentDidCatch(error: unknown) {
        passedOn = error;
      }
      render() {
        return this.state.gone ? null : this.props.children;
      }
    }
    const { redirect } =
      await vi.importActual<typeof import("next/navigation")>(
        "next/navigation",
      );
    const printed = vi.spyOn(console, "error").mockImplementation(() => {});
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <NextBoundary>
          <NewTaskDialog
            personas={PERSONAS}
            action={async () => redirect("/activity/tasks/t_new")}
          />
        </NextBoundary>
      </NextIntlClientProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: /new task/i }));
    await fillGoalAndPersona("Kai");
    fireEvent.click(screen.getByRole("button", { name: /start now/i }));
    await waitFor(() =>
      expect(passedOn).toMatchObject({ message: "NEXT_REDIRECT" }),
    );
    printed.mockRestore();
  });

  it("refuses a past instant honestly — no silent no-op", async () => {
    renderDialog();
    fireEvent.click(screen.getByRole("button", { name: /new task/i }));
    await fillGoalAndPersona();
    fireEvent.change(screen.getByLabelText("When (optional)"), {
      target: { value: "2020-01-05T09:30" },
    });
    expect(
      await screen.findByText("Pick a time in the future."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /schedule for later/i }),
    ).toBeDisabled();
    expect(createSchedule).not.toHaveBeenCalled();
  });

  it("renders nothing without personas (no dead-end dialog)", () => {
    const { container } = render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <NewTaskDialog personas={[]} action={vi.fn()} />
      </NextIntlClientProvider>,
    );
    expect(container).toBeEmptyDOMElement();
  });
});

describe("NewTaskCta (R11-B2)", () => {
  it("renders the hand-off invitation with the dialog trigger", () => {
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <NewTaskCta personas={PERSONAS} action={vi.fn()} />
      </NextIntlClientProvider>,
    );
    expect(screen.getByText("Hand off something new")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /new task/i }),
    ).toBeInTheDocument();
  });
});
