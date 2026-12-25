"use client";

import { useRouter } from "next/navigation";
import { useFormatter, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { unwrap } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { useApi } from "@/lib/api/use-api";
import { usdFromCredits } from "@/lib/money";

type Month = components["schemas"]["MonthUsageResponse"];
type Choice = components["schemas"]["BackgroundLimitRequest"];

/** Whether the stored month already is what this choice asked for. */
function isStored(choice: Choice, month: Month): boolean {
  return choice.continue_month
    ? !month.paused_until
    : month.limit_enabled === choice.enabled;
}

/**
 * Settings, Usage: how much background work used of its limit, the button that lets it go on
 * for this month, and the switch for the limit (R9-094).
 *
 * Everything shown is what the server says is stored, never what was pressed. While a choice
 * is being saved the old state stays, and a press then does nothing. When an answer got lost
 * the month is read again, since the choice can be stored although nobody told us (R9-436).
 *
 * Without a limit (self-hosted, or switched off by the operator) nothing is rendered.
 */
export function BackgroundLimitSetting({
  initial,
  timezone,
}: {
  readonly initial: Month;
  /** The person's saved zone: the month turns on another day in another zone. */
  readonly timezone: string;
}) {
  const t = useTranslations("settings");
  const format = useFormatter();
  const api = useApi();
  const router = useRouter();
  const labelId = useId();
  const hintId = useId();
  const switchRef = useRef<HTMLButtonElement>(null);
  const [month, setMonth] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => setMonth(initial), [initial]);

  function show(stored: Month): Month {
    setMonth(stored);
    // The month turned, or a plan changed, while this page was open: the rest of the card is
    // about the old one.
    if (stored.month_start !== month.month_start) router.refresh();
    return stored;
  }

  /** Save it, and give back the month as it is stored then; null when that is not known. */
  async function save(choice: Choice): Promise<Month | null> {
    if (busy) return null;
    setBusy(true);
    setError(null);
    try {
      return show(
        await unwrap(
          await api.PATCH("/v1/me/background-limit", { body: choice }),
        ),
      );
    } catch {
      const stored = await api
        .GET("/v1/me/usage/month")
        .then(unwrap)
        .catch(() => null);
      if (stored === null) {
        setError(t("backgroundLimitUnknown"));
        return null;
      }
      if (!isStored(choice, stored)) setError(t("backgroundLimitFailed"));
      return show(stored);
    } finally {
      setBusy(false);
    }
  }

  async function continueThisMonth() {
    const stored = await save({ continue_month: month.month_start });
    // The button goes away once it worked, and the keyboard must not be left nowhere.
    if (stored !== null && !stored.paused_until) switchRef.current?.focus();
  }

  const { limit, background_used: used } = month;
  if (limit === null || limit === undefined) return null;
  const paused = Boolean(month.paused_until);
  const on = month.limit_enabled === true;

  return (
    <div
      className="flex flex-col gap-2"
      data-slot="background-limit"
      aria-busy={busy}
    >
      <div aria-live="polite">
        <p data-slot="background-limit-month">
          {t("backgroundLimitMonth", {
            used: usdFromCredits(used),
            limit: usdFromCredits(limit),
            date: format.dateTime(new Date(month.month_end), {
              month: "long",
              day: "numeric",
              timeZone: timezone,
            }),
          })}
        </p>
        {paused ? (
          <p data-slot="background-limit-paused">
            {t("backgroundLimitPaused")}
          </p>
        ) : on && used >= limit ? (
          <p data-slot="background-limit-continued">
            {t("backgroundLimitContinued")}
          </p>
        ) : null}
      </div>
      {paused ? (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="aria-disabled:opacity-50"
            aria-disabled={busy}
            aria-describedby={hintId}
            onClick={continueThisMonth}
          >
            {t("backgroundLimitContinue")}
          </Button>
          <span id={hintId} className="type-caption">
            {t("backgroundLimitContinueHint")}
          </span>
        </div>
      ) : null}
      <div className="flex items-center justify-between gap-4">
        <span id={labelId}>{t("backgroundLimitSwitch")}</span>
        <button
          ref={switchRef}
          type="button"
          role="switch"
          aria-checked={on}
          aria-labelledby={labelId}
          aria-disabled={busy}
          onClick={() => save({ enabled: !on })}
          className="v-toggle aria-disabled:opacity-50"
          data-on={on ? "true" : "false"}
          data-slot="background-limit-switch"
        />
      </div>
      {error !== null ? (
        <p
          className="type-caption"
          role="alert"
          data-slot="background-limit-error"
        >
          {error}
        </p>
      ) : null}
    </div>
  );
}
