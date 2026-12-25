/**
 * Spec A10 (T5/T6) — the "New reminder" flow: build → preview → confirm → create,
 * quiet-hours accept-the-edge/override, and the per-dialog idempotency key (A10-D-6).
 * The picker is A8's builder REUSED (the dialog renders `recurrence-builder`'s testid —
 * grep-proof of reuse, not re-authoring); the client fns are mocked at the module seam.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";

import messages from "@/i18n/messages/en.json";
import type { ReschedulePreview } from "@/lib/api/schedule-client";
import { applyQuietEdge, CreateReminderDialog } from "./create-reminder-dialog";
import type { CadenceInput } from "./recurrence-builder";

const client = vi.hoisted(() => ({
  previewCreate: vi.fn(),
  createSchedule: vi.fn(),
}));

vi.mock("@/auth", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));
vi.mock("@/lib/api/schedule-client", () => ({
  previewCreate: client.previewCreate,
  createSchedule: client.createSchedule,
}));

const _PREVIEW: ReschedulePreview = {
  human_terms: "every day at 09:00",
  timezone: "Europe/Oslo",
  next_fire: "2026-07-06T07:00:00Z",
  quiet_hours_offer: null,
};

function makeDialog(onCreated = vi.fn().mockResolvedValue(undefined)) {
  const onClose = vi.fn();
  render(
    // R11-B3: the shared PersonaPicker inside needs the intl provider; the
    // dialog + builder copy now lives in en.json, so render the real catalogue.
    <NextIntlClientProvider locale="en" messages={messages}>
      <CreateReminderDialog
        personas={[
          { id: "p1", name: "Astrid" },
          { id: "p2", name: "Iris" },
        ]}
        defaultTimezone="Europe/Oslo"
        onClose={onClose}
        onCreated={onCreated}
      />
    </NextIntlClientProvider>,
  );
  return { onClose, onCreated };
}

function timeInput(): HTMLInputElement {
  // The builder's label wraps text + input + tz span (mixed content), which defeats
  // getByLabelText — select the reused A8 input by its stable id instead.
  return document.querySelector("#recur-time") as HTMLInputElement;
}

async function fillRequired() {
  fireEvent.change(screen.getByLabelText(/what should i do for you/i), {
    target: { value: "send me a morning brief" },
  });
  // R11-B3: the shared persona picker replaced the select — open + pick.
  fireEvent.click(screen.getByLabelText(/who should run it/i));
  fireEvent.click(await screen.findByRole("menuitem", { name: /Astrid/ }));
  // Touch the reused A8 builder (the time input) so it emits a cadence.
  fireEvent.change(timeInput(), { target: { value: "08:30" } });
}

beforeEach(() => {
  vi.clearAllMocks();
  client.previewCreate.mockResolvedValue(_PREVIEW);
  client.createSchedule.mockResolvedValue({
    task_id: "t",
    schedule_id: "s",
    created: true,
    ..._PREVIEW,
  });
});

describe("CreateReminderDialog", () => {
  it("emits the default cadence on mount so Preview enables with an untouched picker (R4-C1-24)", async () => {
    makeDialog();
    // subject + persona ONLY — do NOT touch the recurrence builder.
    fireEvent.change(screen.getByLabelText(/what should i do for you/i), {
      target: { value: "send me a morning brief" },
    });
    fireEvent.click(screen.getByLabelText(/who should run it/i));
    fireEvent.click(await screen.findByRole("menuitem", { name: /Astrid/ }));
    // The builder announced "Every day at 09:00" on mount, so the cadence gate passes
    // without the user touching the picker (R4-C1-24: Preview/Create was dead otherwise).
    expect(screen.getByRole("button", { name: "Preview" })).toBeEnabled();
  });

  it("shows an example of something a persona actually does for you (issue #12)", () => {
    // The old placeholder ("stretch for five minutes") described a chore the USER does,
    // which taught the wrong thing about the feature on the one screen where it is being
    // explained. The example has to be work a persona can carry out on your behalf.
    makeDialog();
    const field = screen.getByLabelText(/what should i do for you/i);
    expect(field).toHaveAttribute(
      "placeholder",
      messages.schedule.create.subjectPlaceholder,
    );
    expect(field.getAttribute("placeholder")).toMatch(
      /send me a morning brief of my calendar and top news/i,
    );
    expect(field.getAttribute("placeholder")).not.toMatch(/stretch/i);
  });

  it("reuses A8's builder and gates Preview on subject + persona + cadence", async () => {
    makeDialog();
    expect(screen.getByTestId("recurrence-builder")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview" })).toBeDisabled();
    await fillRequired();
    expect(screen.getByRole("button", { name: "Preview" })).toBeEnabled();
  });

  it("previews the engine echo, then confirms through the create door", async () => {
    const onCreated = vi.fn().mockResolvedValue(undefined);
    makeDialog(onCreated);
    await fillRequired();

    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() =>
      expect(screen.getByTestId("create-preview")).toHaveTextContent(
        "When: every day at 09:00 · Europe/Oslo",
      ),
    );
    expect(client.previewCreate).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    const body = client.createSchedule.mock.calls[0][1];
    expect(body.persona_id).toBe("p1");
    expect(body.subject).toBe("send me a morning brief");
    expect(body.timezone).toBe("Europe/Oslo");
    expect(body.pattern?.kind).toBe("daily");
    expect(body.idempotency_key).toMatch(/[0-9a-f-]{36}/); // minted once per dialog-open
  });

  it("threads notify_on_fire=true by default (the bell checkbox is checked)", async () => {
    const onCreated = vi.fn().mockResolvedValue(undefined);
    makeDialog(onCreated);
    await fillRequired();
    // Default ON — it's a reminder; you want reminding.
    expect(
      screen.getByRole("checkbox", { name: /notify me in the bell/i }),
    ).toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() =>
      expect(screen.getByTestId("create-preview")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(client.createSchedule.mock.calls[0][1].notify_on_fire).toBe(true);
  });

  it("sends notify_on_fire=false when the bell checkbox is unchecked", async () => {
    const onCreated = vi.fn().mockResolvedValue(undefined);
    makeDialog(onCreated);
    await fillRequired();
    fireEvent.click(
      screen.getByRole("checkbox", { name: /notify me in the bell/i }),
    );
    expect(
      screen.getByRole("checkbox", { name: /notify me in the bell/i }),
    ).not.toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() =>
      expect(screen.getByTestId("create-preview")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(client.createSchedule.mock.calls[0][1].notify_on_fire).toBe(false);
  });

  it("offers the quiet-hours edge; accepting re-times and re-previews (never blocks)", async () => {
    client.previewCreate.mockResolvedValueOnce({
      ..._PREVIEW,
      quiet_hours_offer: "06:00",
    });
    makeDialog();
    await fillRequired();

    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() =>
      expect(screen.getByTestId("quiet-offer")).toHaveTextContent(
        "inside your quiet hours",
      ),
    );
    // Confirm stays available — override is the user's right (warn, never block).
    expect(screen.getByRole("button", { name: "Confirm" })).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "Move to 06:00" }));
    await waitFor(() => expect(client.previewCreate).toHaveBeenCalledTimes(2));
    const retimed = client.previewCreate.mock.calls[1][1];
    expect(retimed.pattern?.hour).toBe(6);
    expect(retimed.pattern?.minute).toBe(0);
  });

  it.each([
    ["background_work_unavailable", "Background work needs Postgres."],
    ["internal_error", messages.schedule.create.createFailed],
  ])("a create refused with %s says: %s (R9-476)", async (code, shown) => {
    client.createSchedule.mockRejectedValueOnce(
      Object.assign(new Error("Background work needs Postgres."), { code }),
    );
    const { onCreated } = makeDialog();
    await fillRequired();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    expect(await screen.findByText(shown)).toBeInTheDocument();
    expect(onCreated).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/what should i do for you/i)).toHaveValue(
      "send me a morning brief",
    );
  });

  it("invalidates the preview when the cadence changes (confirm only a fresh echo)", async () => {
    makeDialog();
    await fillRequired();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() =>
      expect(screen.getByTestId("create-preview")).toBeInTheDocument(),
    );

    fireEvent.change(timeInput(), { target: { value: "10:30" } });
    expect(screen.queryByTestId("create-preview")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview" })).toBeInTheDocument();
  });
});

describe("applyQuietEdge", () => {
  it("re-times a recurring pattern to the edge", async () => {
    const cadence: CadenceInput = {
      pattern: { kind: "daily", hour: 9, minute: 0 },
      one_time_at: null,
    };
    const out = applyQuietEdge(cadence, "06:30", "Europe/Oslo");
    expect(out.pattern).toMatchObject({ hour: 6, minute: 30 });
  });

  it("re-times a one-time instant to the edge on its day in the named zone", async () => {
    // 01:00 on the 2nd in Tokyo is still the 1st in UTC and further west.
    const out = applyQuietEdge(
      { pattern: null, one_time_at: "2026-08-01T16:00:00Z" },
      "06:30",
      "Asia/Tokyo",
    );
    expect(out.one_time_at).toBe("2026-08-01T21:30:00.000Z"); // the 2nd, 06:30 in Tokyo
  });
});

describe("RecurrenceBuilder one-time kind (A10-D-5)", () => {
  it.each([
    ["Europe/Oslo", "2026-08-01T07:00:00.000Z"],
    ["Asia/Tokyo", "2026-08-01T00:00:00.000Z"],
  ])(
    "a typed moment is a time in the zone the form names: %s",
    async (timezone, instant) => {
      // R9-422: it was read in the browser's zone while the form named the saved one.
      const { RecurrenceBuilder } = await import("./recurrence-builder");
      const seen: CadenceInput[] = [];
      render(
        <NextIntlClientProvider locale="en" messages={messages}>
          <RecurrenceBuilder
            timezone={timezone}
            onChange={(c) => seen.push(c)}
            initial={{ pattern: null, one_time_at: instant }}
          />
        </NextIntlClientProvider>,
      );
      const input = document.querySelector("#recur-once") as HTMLInputElement;
      expect(input.value).toBe("2026-08-01T09:00");
      expect(screen.getByText(`(time in ${timezone})`)).toBeInTheDocument();
      expect(seen.at(-1)?.one_time_at).toBe(instant);
    },
  );

  it("emits one_time_at (never a pattern) for Once, at…", async () => {
    const { RecurrenceBuilder } = await import("./recurrence-builder");
    const seen: CadenceInput[] = [];
    render(
      <NextIntlClientProvider locale="en" messages={messages}>
        <RecurrenceBuilder
          timezone="Europe/Oslo"
          onChange={(c) => seen.push(c)}
        />
      </NextIntlClientProvider>,
    );
    // R11-B3: the kind selector is the kit's chip row now — click, not change.
    fireEvent.click(screen.getByRole("button", { name: "Once" }));
    fireEvent.change(
      document.querySelector("#recur-once") as HTMLInputElement,
      { target: { value: "2026-08-01T09:00" } },
    );
    const last = seen.at(-1);
    expect(last?.pattern).toBeNull();
    expect(last?.one_time_at).toBe("2026-08-01T07:00:00.000Z"); // 09:00 in Oslo
  });
});
