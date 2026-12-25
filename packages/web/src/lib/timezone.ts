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

/** The saved zone, or `other` when none is saved or this machine cannot show it. */
export function timezoneOr(
  saved: string | null | undefined,
  other: string,
): string {
  return saved && nameHere(saved) !== null ? saved : other;
}

/** The saved zone, or the browser's when none is saved or this browser cannot show it. */
export function timezoneToShow(saved: string | null | undefined): string {
  return timezoneOr(saved, browserTimezone());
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

/**
 * The instant a clock in `zone` shows `local` (a `datetime-local` value), as an ISO string.
 *
 * On a day the clocks change it answers as the server does (`localize_to_utc`): a time that
 * comes twice is the first one, and a time that is skipped moves on by the skipped hour, so
 * 02:30 becomes 03:30. Both are what the offset from before the change gives.
 */
export function fromWallClock(local: string, zone: string): string {
  const asUtc = Date.parse(`${local}Z`);
  const withOffsetOf = (instant: number) => {
    const shown = toWallClock(new Date(instant).toISOString(), zone);
    const minute = Math.floor(instant / 60_000) * 60_000;
    return new Date(asUtc - (Date.parse(`${shown}Z`) - minute)).toISOString();
  };
  // No zone is a day away from UTC, so these lie safely before and after any change that day.
  const before = withOffsetOf(asUtc - 86_400_000);
  if (toWallClock(before, zone) === local) return before;
  const after = withOffsetOf(asUtc + 86_400_000);
  return toWallClock(after, zone) === local ? after : before;
}
