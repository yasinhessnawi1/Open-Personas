"use client";

import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { unwrap } from "@/lib/api/client";
import { useApi } from "@/lib/api/use-api";
import { browserTimezone, sameTimezone, timezoneChoices } from "@/lib/timezone";

/**
 * Settings: the saved time zone, and how to change it (R9-422).
 *
 * The app saves the browser's zone once, so somebody who has moved needs a place to correct it.
 * When this browser is in another zone the row says so and offers the switch with one press. It
 * never switches by itself: on a trip the home zone is usually the right one.
 */
export function TimezoneSetting() {
  const t = useTranslations("settings");
  const api = useApi();
  // undefined until the profile is read. No row before that, nor when the read failed: a
  // control that cannot show what is saved would mislead.
  const [saved, setSaved] = useState<string | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const profile = await unwrap(await api.GET("/v1/me/profile"));
        if (active) setSaved(profile.timezone ?? null);
      } catch {
        // No profile, no row.
      }
    })();
    return () => {
      active = false;
    };
  }, [api]);

  if (saved === undefined) return null;

  const browser = browserTimezone();
  const differs = saved === null || !sameTimezone(saved, browser);

  async function save(timezone: string) {
    setBusy(true);
    setFailed(false);
    try {
      const profile = await unwrap(
        await api.PATCH("/v1/me/profile", { body: { timezone } }),
      );
      setSaved(profile.timezone ?? null);
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="v-set-row" data-slot="settings-timezone">
      <div className="min-w-0">
        <label className="v-set-row__t" htmlFor="settings-timezone">
          {t("timezone")}
        </label>
        <div className="v-set-row__d">{t("timezoneHint")}</div>
        {differs ? (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <span className="type-caption">
              {t("timezoneBrowser", { timezone: browser })}
            </span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={busy}
              onClick={() => save(browser)}
            >
              {t("timezoneSwitch", { timezone: browser })}
            </Button>
          </div>
        ) : null}
        {failed ? (
          <p className="type-caption mt-2" role="alert">
            {t("timezoneFailed")}
          </p>
        ) : null}
      </div>
      <select
        id="settings-timezone"
        value={saved ?? ""}
        disabled={busy}
        onChange={(e) => save(e.target.value)}
        className="h-9 max-w-56 rounded-md border border-input bg-transparent px-2 text-sm shadow-xs"
      >
        {saved === null ? (
          <option value="" disabled>
            {t("timezoneNone")}
          </option>
        ) : null}
        {timezoneChoices(saved === null ? [browser] : [saved, browser]).map(
          (zone) => (
            <option key={zone} value={zone}>
              {zone}
            </option>
          ),
        )}
      </select>
    </div>
  );
}
