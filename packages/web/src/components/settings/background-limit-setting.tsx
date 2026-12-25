"use client";

import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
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

/** The one that was read later. An answer from before a change can arrive after it. */
function newer(a: Month, b: Month): Month {
  return Date.parse(a.as_of) >= Date.parse(b.as_of) ? a : b;
}

/**
 * Settings, Usage: how much background work used of its limit, the button that lets it go on
 * for this month, and the switch for the limit (R9-094).
 *
 * Everything shown is what the server says is stored, never what was pressed. While a choice
 * is being saved the old state stays, and a press then does nothing. When an answer got lost
 * the month is read again, since the choice can be stored although nobody told us (R9-436).
 * A page that was read before the choice was stored never replaces what is stored since.
 *
 * Without a limit (self-hosted, or switched off by the operator) nothing is rendered.
 */
export function BackgroundLimitSetting({
  initial,
}: {
  readonly initial: Month;
}) {
  const t = useTranslations("settings");
  const api = useApi();
  const router = useRouter();
  const labelId = useId();
  const continueHintId = useId();
  const switchHintId = useId();
  const statusRef = useRef<HTMLParagraphElement>(null);
  const [month, setMonth] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => setMonth((shown) => newer(initial, shown)), [initial]);

  function show(choice: Choice, stored: Month): Month {
    setMonth((shown) => newer(stored, shown));
    if (!isStored(choice, stored)) {
      const moved = stored.month_start !== month.month_start;
      setError(
        t(
          choice.continue_month && moved
            ? "backgroundLimitMonthMoved"
            : "backgroundLimitFailed",
        ),
      );
    }
    // Also drops the page the browser kept for Back, which still has the old state.
    router.refresh();
    return stored;
  }

  /** Save it, and give back the month as it is stored then; null when that is not known. */
  async function save(choice: Choice): Promise<Month | null> {
    if (busy) return null;
    setBusy(true);
    setError(null);
    try {
      return show(
        choice,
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
      return show(choice, stored);
    } finally {
      setBusy(false);
    }
  }

  async function continueThisMonth() {
    const asked = month.month_start;
    const stored = await save({ continue_month: asked });
    // The button goes away once it worked, or stands for another month now. The keyboard goes
    // to a line that does nothing: Enter held a moment too long must not decide anything more.
    if (stored && (!stored.paused_until || stored.month_start !== asked)) {
      statusRef.current?.focus();
    }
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
        <p ref={statusRef} tabIndex={-1} data-slot="background-limit-month">
          {on
            ? t("backgroundLimitMonth", {
                used: usdFromCredits(used),
                limit: usdFromCredits(limit),
              })
            : t("backgroundLimitMonthOff", { used: usdFromCredits(used) })}
        </p>
        <p>{t("backgroundLimitWhat")}</p>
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
            aria-describedby={continueHintId}
            onClick={continueThisMonth}
          >
            {t("backgroundLimitContinue")}
          </Button>
          <span id={continueHintId} className="type-caption">
            {t("backgroundLimitContinueHint")}
          </span>
        </div>
      ) : null}
      <div className="flex items-center justify-between gap-4">
        <div>
          <p id={labelId}>{t("backgroundLimitSwitch")}</p>
          <p id={switchHintId} className="type-caption">
            {t("backgroundLimitSwitchHint")}
          </p>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={on}
          aria-labelledby={labelId}
          aria-describedby={switchHintId}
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
