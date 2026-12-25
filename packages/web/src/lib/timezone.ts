/**
 * Wall-clock time in a named IANA zone (R9-422).
 *
 * The zone somebody saved need not be the browser's: they moved, or they are on a trip. A time
 * typed on a page that names one zone must be booked in that zone, and `Date` alone only knows
 * the browser's.
 */

export function browserTimezone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone;
}

/** The browser's own name for `zone`, or null for a zone it does not know. */
function nameHere(zone: string): string | null {
  try {
    return new Intl.DateTimeFormat("en", { timeZone: zone }).resolvedOptions()
      .timeZone;
  } catch {
    return null;
  }
}

/** Two names of one zone are equal: some browsers say Asia/Calcutta, others Asia/Kolkata. */
export function sameTimezone(a: string, b: string): boolean {
  return a === b || (nameHere(a) !== null && nameHere(a) === nameHere(b));
}

/** The saved zone, or the browser's when none is saved or this browser cannot show it. */
export function timezoneToShow(saved: string | null | undefined): string {
  return saved && nameHere(saved) !== null ? saved : browserTimezone();
}

/** Every zone to choose from, with `also` in the list whatever the browser calls it. */
export function timezoneChoices(also: readonly string[]): string[] {
  return [
    ...new Set([...Intl.supportedValuesOf("timeZone"), "UTC", ...also]),
  ].sort();
}

/** What a clock in `zone` shows at `iso`, as a `datetime-local` value: "2026-08-01T09:00". */
export function toWallClock(iso: string, zone: string): string {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: zone,
    hourCycle: "h23",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).formatToParts(new Date(iso));
  const part = (type: string) =>
    parts.find((p) => p.type === type)?.value ?? "";
  const year = part("year").padStart(4, "0");
  return `${year}-${part("month")}-${part("day")}T${part("hour")}:${part("minute")}`;
}

/** The instant a clock in `zone` shows `local` (a `datetime-local` value), as an ISO string. */
export function fromWallClock(local: string, zone: string): string {
  const asUtc = Date.parse(`${local}Z`);
  const aheadAt = (instant: number) =>
    Date.parse(`${toWallClock(new Date(instant).toISOString(), zone)}Z`) -
    instant;
  // The offset is asked twice: the first guess can lie on the other side of a clock change.
  const guess = asUtc - aheadAt(asUtc);
  return new Date(asUtc - aheadAt(guess)).toISOString();
}
