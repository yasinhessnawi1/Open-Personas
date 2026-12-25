"use client";

import { useEffect, useRef } from "react";
import { useApi } from "@/lib/api/use-api";
import { browserTimezone } from "@/lib/timezone";

/**
 * Saves the browser's time zone to the profile when none is saved yet (R9-422).
 *
 * A time said in chat ("every morning at 8") is read in the saved zone, and nothing else
 * ever saves one: without this it is read in the server's default. Headless, mounted once
 * in the app shell, for both editions.
 *
 * A saved zone is never replaced. Someone who travels keeps their home zone, and every
 * confirmation names the zone it used. A read that failed does not say that none is saved,
 * so nothing is written then; the next page load asks again.
 */
export function TimezoneSaver() {
  const api = useApi();
  const asked = useRef(false);

  useEffect(() => {
    if (asked.current) return;
    asked.current = true;
    void (async () => {
      try {
        const { data } = await api.GET("/v1/me/profile");
        if (!data || data.timezone) return;
        await api.PATCH("/v1/me/profile", {
          body: { timezone: browserTimezone() },
        });
      } catch {
        // Best effort: it must never disturb the page, and the next load asks again.
      }
    })();
  }, [api]);

  return null;
}
