import { describe, expect, it } from "vitest";
import {
  browserTimezone,
  fromWallClock,
  sameTimezone,
  timezoneChoices,
  timezoneToShow,
  toWallClock,
} from "./timezone";

describe("a wall clock in a named zone", () => {
  it.each([
    ["Europe/Oslo", "2026-08-01T09:00", "2026-08-01T07:00:00.000Z"],
    ["Europe/Oslo", "2026-12-01T09:00", "2026-12-01T08:00:00.000Z"],
    ["America/New_York", "2026-08-01T21:30", "2026-08-02T01:30:00.000Z"],
    ["Asia/Kolkata", "2026-08-01T00:15", "2026-07-31T18:45:00.000Z"],
    // The day the clocks change, before and after the change.
    ["Europe/Oslo", "2026-03-29T01:30", "2026-03-29T00:30:00.000Z"],
    ["Europe/Oslo", "2026-03-29T03:30", "2026-03-29T01:30:00.000Z"],
    ["America/New_York", "2026-11-01T03:00", "2026-11-01T08:00:00.000Z"],
  ])("%s %s is one instant, there and back", (zone, local, instant) => {
    expect(fromWallClock(local, zone)).toBe(instant);
    expect(toWallClock(instant, zone)).toBe(local);
  });
});

describe("which zone is shown", () => {
  it("is the saved one, and the browser's when there is none it can show", () => {
    expect(timezoneToShow("Asia/Tokyo")).toBe("Asia/Tokyo");
    expect(timezoneToShow(null)).toBe(browserTimezone());
    expect(timezoneToShow("Mars/Phobos")).toBe(browserTimezone());
  });

  it("knows two names of one zone, and two zones apart", () => {
    expect(sameTimezone("Asia/Calcutta", "Asia/Kolkata")).toBe(true);
    expect(sameTimezone("Europe/Oslo", "Asia/Tokyo")).toBe(false);
    expect(sameTimezone("Mars/Phobos", "Mars/Deimos")).toBe(false);
  });

  it("offers a zone the browser does not list, once", () => {
    const choices = timezoneChoices(["Mars/Phobos", "Europe/Oslo"]);
    expect(choices).toContain("Mars/Phobos");
    expect(choices.filter((zone) => zone === "Europe/Oslo")).toHaveLength(1);
  });
});
