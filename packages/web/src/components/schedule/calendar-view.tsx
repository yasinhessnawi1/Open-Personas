"use client";

/**
 * Spec A8 (T8/T9) — the calendar surface: agenda / week / month over the occurrences API.
 *
 * All three views render ONLY what the occurrences API returns (the one engine, criterion 5) — no
 * client-side recurrence math. The month/week grids are pure LAYOUT over the same helpers
 * (`occurrencesByDay` / `historyByDay` / `monthGridWeeks` / `weekDays`, unit-tested). Truncation is
 * shown honestly (bar 2) and fire-status markers render in every view (bar 6). A reschedule opens
 * the twin of the chat verb: pick a cadence → PREVIEW (the engine's next-fire + full clause +
 * quiet-hours warn) → confirm → apply through the SAME CAS door (bar 4).
 *
 * R11-B3 — the persona-web v3 register (ui_kits 3 schedule.html): mono kicker + Fraunces title,
 * the WHOLE agenda row is the reschedule door (identity rail, mono time, executor who-line,
 * chevron), a mono dow header + today ring + separated cells on the grids, week chips carry
 * time+terms while month chips clamp to three with an honest "+N more", and the dialogs are
 * titled panels. Same engine, same doors — only the register changed.
 */

import { ChevronRight, Info } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useAuth } from "@/auth";
import { useConfirm } from "@/components/providers/confirm-provider";
import { useNotify } from "@/components/providers/notification-provider";
import { Button } from "@/components/ui/button";
import {
  applyReschedule,
  deleteSchedule,
  fetchOccurrences,
  previewReschedule,
  type ReschedulePreview,
  ScheduleApiError,
  type ScheduleCadence,
} from "@/lib/api/schedule-client";
import { useSavedTimezone } from "@/lib/hooks/use-saved-timezone";
import { useSidebarRefresh } from "@/lib/hooks/use-sidebar-refresh";
import { personaIdentityStyle } from "@/lib/persona-identity";
import {
  dayKey,
  type FireStatus,
  fireStatusLabel,
  groupByDay,
  historyByDay,
  monthGridWeeks,
  type Occurrence,
  type OccurrencesResult,
  occurrencesByDay,
  occurrenceTime,
  truncationNotice,
  weekDays,
} from "@/lib/schedule/agenda";
import {
  CreateReminderDialog,
  type ReminderPersona,
} from "./create-reminder-dialog";
import {
  type CadenceInput,
  canSeedBuilder,
  RecurrenceBuilder,
} from "./recurrence-builder";

const WINDOW_DAYS = 45;
const MONTH_CELL_CAP = 3;
type View = "agenda" | "week" | "month";

/** RRULE weekday tokens for the grid head; labels come from
 * `schedule.recurrence.weekday.<token>` (shared with the recurrence builder). */
const DOW = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"] as const;

/** Identity style per occurrence; a persona-less schedule reads NEUTRAL — the
 * root identity default is the terracotta primary, and a page of accent-orange
 * rails is noise, not information (R11-B3). */
const _cellStyle = (occ: Occurrence): React.CSSProperties =>
  occ.persona_id
    ? personaIdentityStyle({ id: occ.persona_id })
    : ({
        "--v-id": "color-mix(in oklch, var(--foreground) 30%, transparent)",
      } as React.CSSProperties);

export interface CalendarViewProps {
  /** The owner's personas — the create dialog's executor picker (Spec A10, A10-D-3)
   * AND the agenda rows' who-line (R11-B3). */
  personas?: ReminderPersona[];
  /** The saved profile timezone, which the calendar shows and books in (browser tz when it is
   * null). Unset (the chat panel), the calendar reads the profile itself. */
  defaultTimezone?: string | null;
  /**
   * R9-024: scope the calendar to one persona's schedules — the chat right-panel instance.
   * Unset (the `/schedule` page) shows every owned schedule, exactly as before (the
   * server-side filter is additive-optional — same component, no fork).
   */
  personaId?: string;
  /**
   * R11-B3 rider — the kit's `schedule-persona.html` PANEL register for the chat
   * right-rail: agenda-only (no view toggle/grids — "open the full calendar" for
   * those), a full-width New-routine button whose executor is LOCKED to the
   * panel persona, panel-voiced window banner, and no who-line (one persona's
   * panel doesn't need to name them per row). "full" (default) is the
   * `/schedule` page, byte-identical to before.
   */
  variant?: "full" | "panel";
  /** The panel's persona (locks the create executor; drives the banner voice). */
  panelPersona?: ReminderPersona;
}

export function CalendarView({
  personas = [],
  defaultTimezone,
  personaId,
  variant = "full",
  panelPersona,
}: CalendarViewProps) {
  const t = useTranslations("schedule.calendar");
  const { getToken } = useAuth();
  const refreshSidebar = useSidebarRefresh();
  const [data, setData] = useState<OccurrencesResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<Occurrence | null>(null);
  const [creating, setCreating] = useState(false);
  // R9-372: `/schedule?new=<persona id>` opens the create dialog for that persona.
  const newFor = useSearchParams().get("new");
  const newForPersona = personas.find((p) => p.id === newFor);
  const newButtonRef = useRef<HTMLButtonElement>(null);
  const [view, setView] = useState<View>("agenda");
  const tz = useSavedTimezone(defaultTimezone);

  const [from, to] = useMemo(() => {
    const now = new Date();
    const end = new Date(now.getTime() + WINDOW_DAYS * 86_400_000);
    return [now, end] as const;
  }, []);

  const load = useCallback(async () => {
    try {
      setData(await fetchOccurrences(await getToken(), from, to, personaId));
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : t("loadFailed"));
    }
  }, [getToken, from, to, personaId, t]);

  useEffect(() => {
    void load();
  }, [load]);

  if (error) return <p className="v-schedule-error">{error}</p>;
  if (!data || tz === null)
    return <p className="v-schedule-loading">{t("loading")}</p>;

  const notice = truncationNotice(data, tz, t);
  const byDay = occurrencesByDay(data.occurrences, tz);
  const hist = historyByDay(data.history, tz);
  const today = dayKey(from.toISOString(), tz);
  // The grids are laid out around today in that zone, which can be another date than the browser's.
  const [year, month] = today.split("-").map(Number);
  const panel = variant === "panel";
  const closeCreate = () => {
    if (newFor) {
      // While the routine was being created the person may have left the page, or
      // opened the form for another persona: that address is not this form's.
      const { pathname, search } = window.location;
      const own =
        pathname === "/schedule" &&
        new URLSearchParams(search).get("new") === newFor;
      if (!own) return;
      // Next follows this, so the dialog closes and a reload does not reopen it.
      window.history.replaceState(null, "", "/schedule");
    }
    setCreating(false);
  };
  const nameOf = (id: string | null) =>
    !panel && id ? (personas.find((p) => p.id === id)?.name ?? null) : null;

  if (panel) {
    return (
      <section className="v-schedule v-schedule--panel">
        <Button
          type="button"
          className="w-full"
          onClick={() => setCreating(true)}
        >
          {t("newRoutine")}
        </Button>
        <output className="v-schedule-truncation">
          <Info className="size-4 shrink-0" aria-hidden="true" />
          <span>
            {panelPersona
              ? t("panelWindowPersona", {
                  name: panelPersona.name,
                  days: WINDOW_DAYS,
                  count: data.occurrences.length,
                })
              : t("panelWindow", {
                  days: WINDOW_DAYS,
                  count: data.occurrences.length,
                })}
            <a href="/schedule" className="underline underline-offset-2">
              {t("openFull")}
            </a>{" "}
            {t("forGridViews")}
          </span>
        </output>
        <AgendaView
          data={data}
          tz={tz}
          hist={hist}
          nameOf={nameOf}
          onEdit={setEditing}
          onCreate={() => setCreating(true)}
        />
        {editing && (
          <RescheduleDialog
            occurrence={editing}
            current={data?.cadences?.[editing.schedule_id] ?? null}
            personaName={panelPersona?.name ?? null}
            onClose={() => setEditing(null)}
            onApplied={async () => {
              setEditing(null);
              await load();
            }}
          />
        )}
        {creating && (
          <CreateReminderDialog
            personas={panelPersona ? [panelPersona] : personas}
            lockedPersona={panelPersona}
            defaultTimezone={tz}
            onClose={() => setCreating(false)}
            onCreated={async () => {
              setCreating(false);
              await load();
              refreshSidebar();
            }}
          />
        )}
      </section>
    );
  }

  return (
    <section className="v-schedule">
      <header className="v-schedule-head">
        <div>
          <p className="v-schedule-kicker">{t("kicker")}</p>
          <h1>{t("heading")}</h1>
        </div>
        <span className="v-schedule-tz">{t("timesIn", { timezone: tz })}</span>
      </header>

      <div className="v-schedule-toolbar">
        {/* Spec A10 (T5): the user's direct create door (A10-D-9 — preview→confirm IS
            the one explicit confirmation; the write path stays A8's ScheduleStore). */}
        <Button
          ref={newButtonRef}
          type="button"
          onClick={() => setCreating(true)}
        >
          {t("newRoutine")}
        </Button>
        <div className="v-schedule-views">
          {(["agenda", "week", "month"] as const).map((v) => (
            <button
              key={v}
              type="button"
              aria-pressed={view === v}
              onClick={() => setView(v)}
            >
              {v === "agenda"
                ? t("viewAgenda")
                : v === "week"
                  ? t("viewWeek")
                  : t("viewMonth")}
            </button>
          ))}
        </div>
      </div>

      {/* The honest truncation banner — shown in every view, never an infinite calendar. */}
      {notice && (
        <output className="v-schedule-truncation">
          <Info className="size-4 shrink-0" aria-hidden="true" />
          {notice}
        </output>
      )}

      {view === "agenda" && (
        <AgendaView
          data={data}
          tz={tz}
          hist={hist}
          nameOf={nameOf}
          onEdit={setEditing}
          onCreate={() => setCreating(true)}
        />
      )}
      {view === "week" && (
        <GridView
          variant="week"
          cells={weekDays(new Date(`${today}T00:00:00Z`))}
          byDay={byDay}
          tz={tz}
          hist={hist}
          today={today}
          onEdit={setEditing}
        />
      )}
      {view === "month" && (
        <GridView
          variant="month"
          cells={monthGridWeeks(year, month - 1).flat()}
          byDay={byDay}
          tz={tz}
          hist={hist}
          today={today}
          onEdit={setEditing}
        />
      )}

      {editing && (
        <RescheduleDialog
          occurrence={editing}
          current={data?.cadences?.[editing.schedule_id] ?? null}
          personaName={nameOf(editing.persona_id)}
          onClose={() => setEditing(null)}
          onApplied={async () => {
            setEditing(null);
            await load();
          }}
        />
      )}

      {(creating || newForPersona) && (
        <CreateReminderDialog
          key={newForPersona?.id}
          personas={personas}
          lockedPersona={newForPersona}
          returnFocusTo={newForPersona ? newButtonRef : undefined}
          defaultTimezone={tz}
          onClose={closeCreate}
          onCreated={async () => {
            closeCreate();
            await load(); // the new occurrence appears immediately — same engine read
            // R9-012: the shared sidebar-refresh seam — the Schedule badge
            // re-resolves server-side (soft refresh; calendar state preserved).
            refreshSidebar();
          }}
        />
      )}
    </section>
  );
}

/** A small honest fire-status marker for a day (the one that matters most), or nothing. */
function DayStatus({ statuses }: { statuses: FireStatus[] | undefined }) {
  const t = useTranslations("schedule.calendar");
  if (!statuses || statuses.length === 0) return null;
  const worst: FireStatus = statuses.includes("missed")
    ? "missed"
    : statuses.includes("skipped")
      ? "skipped"
      : statuses.includes("ran_late")
        ? "ran_late"
        : "ran";
  const label = fireStatusLabel(worst, t);
  return (
    <span
      className={`v-day-status v-day-status--${worst}`}
      title={worst === "skipped" ? label : undefined}
    >
      {label}
    </span>
  );
}

/** The display line: WHAT fires (subject), falling back to the cadence clause. */
const occLabel = (occ: Occurrence) => occ.subject?.trim() || occ.human_terms;

/** One agenda row — the WHOLE row opens the reschedule twin (kit `.occ`). */
function OccurrenceRow({
  occ,
  tz,
  name,
  onEdit,
}: {
  occ: Occurrence;
  tz: string;
  name: string | null;
  onEdit: (o: Occurrence) => void;
}) {
  const t = useTranslations("schedule.calendar");
  return (
    <button
      type="button"
      className="v-occurrence-card"
      style={_cellStyle(occ)}
      onClick={() => onEdit(occ)}
      aria-label={t("rescheduleRow", { what: occLabel(occ) })}
      title={occ.human_terms}
    >
      <span className="v-occurrence-time">{occurrenceTime(occ, tz)}</span>
      <span className="v-occurrence-body">
        <span className="v-occurrence-terms">{occLabel(occ)}</span>
        {name ? (
          <span className="v-occurrence-who">
            <span className="v-iddot" aria-hidden="true" />
            {name}
          </span>
        ) : null}
      </span>
      <ChevronRight className="v-occurrence-chev size-4" aria-hidden="true" />
    </button>
  );
}

function AgendaView({
  data,
  tz,
  hist,
  nameOf,
  onEdit,
  onCreate,
}: {
  data: OccurrencesResult;
  tz: string;
  hist: Map<string, FireStatus[]>;
  nameOf: (id: string | null) => string | null;
  onEdit: (o: Occurrence) => void;
  onCreate: () => void;
}) {
  const t = useTranslations("schedule.calendar");
  const groups = groupByDay(data.occurrences, tz);
  if (groups.length === 0)
    return (
      <p className="v-schedule-empty">
        {t("emptyWindow")}{" "}
        <Button type="button" variant="outline" onClick={onCreate}>
          {t("createFirst")}
        </Button>
      </p>
    );
  return (
    <>
      {groups.map((group) => (
        <div key={group.day} className="v-agenda-day">
          <h2 className="v-agenda-heading">
            {group.heading} <DayStatus statuses={hist.get(group.day)} />
          </h2>
          {group.items.map((occ) => (
            <OccurrenceRow
              key={`${occ.schedule_id}-${occ.fire_at}`}
              occ={occ}
              tz={tz}
              name={nameOf(occ.persona_id)}
              onEdit={onEdit}
            />
          ))}
        </div>
      ))}
    </>
  );
}

/** The week + month grids: pure layout over the day-keyed occurrences + history.
 * Week chips carry time + terms (tall cells); month chips clamp to three with an
 * honest "+N more" (kit behaviour — never a silently-overflowing cell). */
function GridView({
  variant,
  cells,
  byDay,
  tz,
  hist,
  today,
  onEdit,
}: {
  variant: "week" | "month";
  cells: string[] | { day: string; inMonth: boolean }[];
  byDay: Map<string, Occurrence[]>;
  tz: string;
  hist: Map<string, FireStatus[]>;
  today: string;
  onEdit: (o: Occurrence) => void;
}) {
  const t = useTranslations("schedule.calendar");
  const tw = useTranslations("schedule.recurrence");
  const normalized = cells.map((c) =>
    typeof c === "string" ? { day: c, inMonth: true } : c,
  );
  return (
    <div>
      <div className="v-dowhead" aria-hidden="true">
        {DOW.map((d) => (
          <span key={d}>{tw(`weekday.${d}`)}</span>
        ))}
      </div>
      <div className={`v-grid v-grid--${variant}`}>
        {normalized.map(({ day, inMonth }) => {
          const items = byDay.get(day) ?? [];
          const shown =
            variant === "month" ? items.slice(0, MONTH_CELL_CAP) : items;
          const more = items.length - shown.length;
          return (
            <div
              key={day}
              className={`v-grid-cell${inMonth ? "" : " v-grid-cell--muted"}${
                day === today ? " v-grid-cell--today" : ""
              }`}
            >
              <div className="v-grid-daynum">
                {Number.parseInt(day.slice(-2), 10)}
                <DayStatus statuses={hist.get(day)} />
              </div>
              {shown.map((occ) => (
                <button
                  key={`${occ.schedule_id}-${occ.fire_at}`}
                  type="button"
                  className="v-grid-occ"
                  style={_cellStyle(occ)}
                  onClick={() => onEdit(occ)}
                  title={occ.human_terms}
                >
                  {occurrenceTime(occ, tz)}
                  {variant === "week" ? ` ${occLabel(occ)}` : null}
                </button>
              ))}
              {more > 0 ? (
                <span className="v-grid-more">
                  {t("moreCount", { count: more })}
                </span>
              ) : null}
            </div>
          );
        })}
      </div>
    </div>
  );
}

interface RescheduleDialogProps {
  occurrence: Occurrence;
  /** R9-178: the schedule's current cadence, so the picker opens on it (null = unknown). */
  current: ScheduleCadence | null;
  personaName: string | null;
  onClose: () => void;
  onApplied: () => Promise<void>;
}

/** The calendar's edit twin: build cadence → preview (engine) → confirm → apply (same door).
 * Inherits the one-time kind from the shared builder (Spec A10, A10-D-5) for free.
 *
 * R9-024: also the delete affordance. Every write (preview/apply/delete) is caught — a 409
 * (`schedule_state_conflict`, R9-023's fired-one-time re-arm guard) surfaces as a named
 * conflict toast; any other failure surfaces a generic one. Never an uncaught rejection. */
function RescheduleDialog({
  occurrence,
  current,
  personaName,
  onClose,
  onApplied,
}: RescheduleDialogProps) {
  const { getToken } = useAuth();
  const { notify } = useNotify();
  const confirm = useConfirm();
  const refreshSidebar = useSidebarRefresh();
  const t = useTranslations("schedule.calendar");
  const tCommon = useTranslations("schedule.common");
  const tc = useTranslations("confirm");
  const [cadence, setCadence] = useState<CadenceInput | null>(null);
  const [preview, setPreview] = useState<ReschedulePreview | null>(null);
  const [busy, setBusy] = useState(false);
  const tz = occurrence.timezone;
  // R9-178: seed the picker with what is set; when it cannot be shown, say so and make the
  // confirm read as the replacement it is.
  const initial: CadenceInput | null = current
    ? { pattern: current.pattern, one_time_at: current.one_time_at }
    : null;
  const seedable = canSeedBuilder(initial);

  const surfaceFailure = useCallback(
    (e: unknown, fallback: string) => {
      if (
        e instanceof ScheduleApiError &&
        e.code === "schedule_state_conflict"
      ) {
        notify({
          level: "error",
          title: t("conflictTitle"),
          body: t("conflictBody"),
        });
        return;
      }
      notify({ level: "error", title: fallback });
    },
    [notify, t],
  );

  async function doPreview() {
    if (!cadence) return;
    setBusy(true);
    try {
      setPreview(
        await previewReschedule(await getToken(), occurrence.schedule_id, {
          pattern: cadence.pattern,
          one_time_at: cadence.one_time_at,
          timezone: tz,
        }),
      );
    } catch (e) {
      surfaceFailure(e, t("previewFailed"));
    } finally {
      setBusy(false);
    }
  }

  async function doApply() {
    if (!cadence) return;
    setBusy(true);
    try {
      await applyReschedule(await getToken(), occurrence.schedule_id, {
        pattern: cadence.pattern,
        one_time_at: cadence.one_time_at,
        timezone: tz,
      });
      await onApplied();
    } catch (e) {
      surfaceFailure(e, t("rescheduleFailed"));
      setBusy(false);
    }
  }

  async function doDelete() {
    const ok = await confirm({
      title: t("deleteConfirmTitle"),
      description: t("deleteConfirmBody"),
      confirmLabel: tc("delete"),
      tone: "danger",
    });
    if (!ok) return;
    setBusy(true);
    try {
      await deleteSchedule(await getToken(), occurrence.schedule_id);
      refreshSidebar(); // R9-012: the Schedule badge reflects the removed row
      await onApplied();
    } catch (e) {
      surfaceFailure(e, t("deleteFailed"));
      setBusy(false);
    }
  }

  return (
    <div
      className="v-reschedule-dialog"
      role="dialog"
      aria-label={t("rescheduleTitle")}
      style={_cellStyle(occurrence)}
    >
      <h2 className="v-dialog-title">{t("rescheduleTitle")}</h2>
      <p className="v-dialog-sub">
        {occurrence.persona_id ? (
          <span className="v-iddot" aria-hidden="true" />
        ) : null}
        {personaName ? `${personaName} · ` : null}
        {occLabel(occurrence)}
      </p>
      {current && seedable ? (
        <p className="v-dialog-sub" data-slot="current-cadence">
          {t("currentCadence", { terms: current.human_terms })}
        </p>
      ) : null}
      {seedable ? null : (
        <p className="v-reschedule-preview" role="note">
          {current
            ? t("cadenceNotPickable", { terms: current.human_terms })
            : t("cadenceUnknown")}
        </p>
      )}
      <RecurrenceBuilder
        timezone={tz}
        onChange={setCadence}
        initial={initial}
      />
      {/* The confirm echo — the SAME full clause chat re-echoes, from the engine preview. */}
      {preview && (
        <p className="v-reschedule-preview">
          <b>{tCommon("whenLabel")}</b> {preview.human_terms} ·{" "}
          {preview.timezone}
          {preview.next_fire &&
            `, ${tCommon("nextRun", {
              when: new Intl.DateTimeFormat(undefined, {
                timeZone: tz,
                weekday: "short",
                day: "numeric",
                month: "short",
              }).format(new Date(preview.next_fire)),
            })}`}
          {preview.quiet_hours_offer &&
            ` ${t("quietOffer", { edge: preview.quiet_hours_offer })}`}
        </p>
      )}
      <div className="v-reschedule-actions">
        <Button type="button" variant="ghost" onClick={onClose} disabled={busy}>
          {tCommon("cancel")}
        </Button>
        <Button
          type="button"
          variant="destructive"
          onClick={doDelete}
          disabled={busy}
        >
          {t("deleteButton")}
        </Button>
        {preview ? (
          <Button type="button" onClick={doApply} disabled={busy || !cadence}>
            {seedable ? tCommon("confirm") : tCommon("replace")}
          </Button>
        ) : (
          <Button type="button" onClick={doPreview} disabled={busy || !cadence}>
            {tCommon("preview")}
          </Button>
        )}
      </div>
    </div>
  );
}
