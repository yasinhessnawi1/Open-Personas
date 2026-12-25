/**
 * R9-024 — <CalendarView> persona-scoping + the delete/conflict-toast wiring.
 *
 * Verifies:
 *   1. An optional `personaId` prop threads through to `fetchOccurrences` (the
 *      chat right-panel instance's server-side filter); omitted, the call is
 *      unfiltered — matching the `/schedule` page's existing behaviour.
 *   2. The reschedule dialog's Delete button: confirms (via `useConfirm`),
 *      calls `deleteSchedule`, refreshes the sidebar, and reloads the list.
 *   3. A `schedule_state_conflict` (409) failure surfaces the NAMED conflict
 *      toast (never an uncaught rejection); a generic failure surfaces the
 *      generic one.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import enMessages from "@/i18n/messages/en.json";
// Resolves through the mock below (which spreads `...actual`) — the REAL
// ScheduleApiError class, so `instanceof` checks in calendar-view.tsx hold.
import { ScheduleApiError } from "@/lib/api/schedule-client";
import type { OccurrencesResult } from "@/lib/schedule/agenda";
import { CalendarView } from "./calendar-view";

const h = vi.hoisted(() => ({
  fetchOccurrences: vi.fn(),
  deleteSchedule: vi.fn(async () => undefined),
  applyReschedule: vi.fn(),
  previewReschedule: vi.fn(),
  confirm: vi.fn(async (_options: { title: string; tone?: string }) => true),
  notify: vi.fn(),
  refreshSidebar: vi.fn(),
  // A STABLE getToken reference (module-level, not re-created per render) —
  // CalendarView's `load` useCallback depends on it; an unstable mock
  // reference here would re-fire the load effect on every unrelated
  // re-render (an artifact of the test double, not of production code,
  // where Clerk's real useAuth() returns a stable function).
  getToken: vi.fn(async () => "test-token"),
  savedTimezone: null as string | null,
  readProfile: vi.fn(),
}));

vi.mock("@/lib/api/use-api", () => {
  const api = {
    GET: async (path: string) => {
      h.readProfile(path);
      return {
        data: { id: "u1", timezone: h.savedTimezone },
        response: new Response(null, { status: 200 }),
      };
    },
  };
  return { useApi: () => api };
});

vi.mock("@/auth", () => ({
  useAuth: () => ({ getToken: h.getToken }),
}));
vi.mock("@/components/providers/confirm-provider", () => ({
  useConfirm: () => h.confirm,
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: h.notify }),
}));
vi.mock("@/lib/hooks/use-sidebar-refresh", () => ({
  useSidebarRefresh: () => h.refreshSidebar,
}));
vi.mock("@/lib/api/schedule-client", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/api/schedule-client")>();
  return {
    ...actual,
    fetchOccurrences: h.fetchOccurrences,
    deleteSchedule: h.deleteSchedule,
    applyReschedule: h.applyReschedule,
    previewReschedule: h.previewReschedule,
  };
});

// The calendar's copy lives in en.json now, so render the real catalogue (the
// component reads schedule.calendar + schedule.common + schedule.recurrence).
const messages = enMessages;

function inTwoDays(): string {
  return new Date(Date.now() + 2 * 86_400_000).toISOString();
}

function resultWith(scheduleId: string): OccurrencesResult {
  return {
    occurrences: [
      {
        schedule_id: scheduleId,
        task_id: "task-1",
        persona_id: "mara",
        fire_at: inTwoDays(),
        timezone: "Europe/Oslo",
        human_terms: "every day at 09:00",
      },
    ],
    history: [],
    window_from: new Date().toISOString(),
    window_to: new Date(Date.now() + 45 * 86_400_000).toISOString(),
    truncated: false,
  };
}

function renderCalendar(personaId?: string) {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <CalendarView personaId={personaId} />
    </NextIntlClientProvider>,
  );
}

describe("CalendarView: one zone for what it shows and what it books (R9-422)", () => {
  beforeEach(() => {
    h.readProfile.mockReset();
    h.savedTimezone = null;
    h.fetchOccurrences.mockReset();
    const result = resultWith("sched-1");
    // 09:00 in Tokyo, which no zone west of it calls the same day and hour.
    result.occurrences[0].fire_at = "2030-08-01T00:00:00Z";
    h.fetchOccurrences.mockResolvedValue(result);
  });

  function open(defaultTimezone?: string | null) {
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <CalendarView defaultTimezone={defaultTimezone} />
      </NextIntlClientProvider>,
    );
  }

  it("shows and books in the saved zone, not in the browser's", async () => {
    open("Asia/Tokyo");
    expect(await screen.findByText("Times in Asia/Tokyo")).toBeInTheDocument();
    expect(screen.getByText("09:00")).toBeInTheDocument();
    expect(h.readProfile).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "New routine" }));
    // The form's daily time names the zone it is booked in.
    expect(await screen.findByText("Asia/Tokyo")).toBeInTheDocument();
  });

  it("reads the saved zone itself where the page does not give it", async () => {
    h.savedTimezone = "Asia/Tokyo";
    open();
    expect(await screen.findByText("Times in Asia/Tokyo")).toBeInTheDocument();
    expect(h.readProfile).toHaveBeenCalledWith("/v1/me/profile");
  });
});

describe("CalendarView — R9-024 persona scoping", () => {
  beforeEach(() => {
    h.fetchOccurrences.mockReset();
    h.deleteSchedule.mockReset().mockResolvedValue(undefined);
    h.applyReschedule.mockReset();
    h.previewReschedule.mockReset();
    h.confirm.mockReset().mockResolvedValue(true);
    h.notify.mockReset();
    h.refreshSidebar.mockReset();
    h.fetchOccurrences.mockResolvedValue(resultWith("sched-1"));
  });

  it("fetches unfiltered when personaId is omitted (the /schedule page's call)", async () => {
    renderCalendar();
    await waitFor(() => expect(h.fetchOccurrences).toHaveBeenCalledTimes(1));
    const [, , , personaIdArg] = h.fetchOccurrences.mock.calls[0];
    expect(personaIdArg).toBeUndefined();
  });

  it("threads personaId through to fetchOccurrences (the chat panel's filter)", async () => {
    renderCalendar("mara");
    await waitFor(() => expect(h.fetchOccurrences).toHaveBeenCalledTimes(1));
    const [, , , personaIdArg] = h.fetchOccurrences.mock.calls[0];
    expect(personaIdArg).toBe("mara");
  });

  it("delete: confirms (danger tone), calls deleteSchedule, refreshes sidebar + reloads", async () => {
    renderCalendar();
    await screen.findByText("every day at 09:00");
    fireEvent.click(
      screen.getByRole("button", { name: /^Reschedule: every day at 09:00/ }),
    );

    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() => expect(h.confirm).toHaveBeenCalledTimes(1));
    expect(h.confirm.mock.calls[0][0]).toMatchObject({ tone: "danger" });

    await waitFor(() =>
      expect(h.deleteSchedule).toHaveBeenCalledWith("test-token", "sched-1"),
    );
    expect(h.refreshSidebar).toHaveBeenCalledTimes(1);
    // The dialog closes + the list reloads (a 2nd fetchOccurrences call).
    await waitFor(() => expect(h.fetchOccurrences).toHaveBeenCalledTimes(2));
  });

  it("delete: a declined confirm never calls deleteSchedule", async () => {
    h.confirm.mockResolvedValue(false);
    renderCalendar();
    await screen.findByText("every day at 09:00");
    fireEvent.click(
      screen.getByRole("button", { name: /^Reschedule: every day at 09:00/ }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() => expect(h.confirm).toHaveBeenCalledTimes(1));
    expect(h.deleteSchedule).not.toHaveBeenCalled();
  });

  it("delete: a 409 schedule_state_conflict surfaces the NAMED conflict toast", async () => {
    h.deleteSchedule.mockRejectedValue(
      new ScheduleApiError(409, "/v1/me/schedule/sched-1", {
        error: "schedule_state_conflict",
        detail: "one-time schedule already fired",
      }),
    );
    renderCalendar();
    await screen.findByText("every day at 09:00");
    fireEvent.click(
      screen.getByRole("button", { name: /^Reschedule: every day at 09:00/ }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));

    await waitFor(() =>
      expect(h.notify).toHaveBeenCalledWith(
        expect.objectContaining({
          level: "error",
          title: "Already fired",
          body: "This reminder already ran. Create a new one instead.",
        }),
      ),
    );
  });

  it("delete: a non-conflict failure surfaces the generic delete-failed toast", async () => {
    h.deleteSchedule.mockRejectedValue(new Error("network down"));
    renderCalendar();
    await screen.findByText("every day at 09:00");
    fireEvent.click(
      screen.getByRole("button", { name: /^Reschedule: every day at 09:00/ }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));

    await waitFor(() =>
      expect(h.notify).toHaveBeenCalledWith(
        expect.objectContaining({
          level: "error",
          title: "Couldn't delete this reminder. Try again.",
        }),
      ),
    );
  });
});
