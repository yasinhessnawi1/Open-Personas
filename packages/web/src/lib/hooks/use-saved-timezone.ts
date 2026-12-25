"use client";

import { useEffect, useState } from "react";
import { unwrap } from "@/lib/api/client";
import { useApi } from "@/lib/api/use-api";
import { timezoneToShow } from "@/lib/timezone";

/**
 * The one zone times are shown in and booked in: the saved one, so "9:00" is the same moment on
 * the calendar, in the forms and in chat (R9-422). The browser's when none is saved.
 *
 * `given` is the saved zone where a page has already read the profile (null: none is saved).
 * Without it the profile is read here, and the answer is null until then, because a time shown
 * in one zone and then in another would be read wrong. A failed read falls back to the
 * browser's zone, which every caller names on screen.
 */
export function useSavedTimezone(given?: string | null): string | null {
  const api = useApi();
  const [read, setRead] = useState<string | null | undefined>(undefined);
  useEffect(() => {
    if (given !== undefined) return;
    let active = true;
    void (async () => {
      let saved: string | null = null;
      try {
        const profile = await unwrap(await api.GET("/v1/me/profile"));
        saved = profile.timezone ?? null;
      } catch {
        // The browser's zone, below.
      }
      if (active) setRead(saved);
    })();
    return () => {
      active = false;
    };
  }, [api, given]);
  const zone = given === undefined ? read : given;
  return zone === undefined ? null : timezoneToShow(zone);
}
