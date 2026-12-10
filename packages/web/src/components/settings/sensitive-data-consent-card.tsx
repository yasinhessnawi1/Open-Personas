"use client";

import { useFormatter, useTranslations } from "next-intl";
import { useCallback, useEffect, useState } from "react";
import { SensitiveDataExplainer } from "@/components/profile/sensitive-data-explainer";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { unwrap } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { useApi } from "@/lib/api/use-api";
import {
  publishSensitiveDataAnswer,
  SENSITIVE_DATA_CONSENT_VERSION,
  type SensitiveDataChoice,
  subscribeSensitiveDataAnswer,
} from "@/lib/sensitive-data-consent";

type Profile = components["schemas"]["UserProfileResponse"];

/**
 * Settings: the sensitive-data answer, and the one click that changes it
 * (D-OWNER-12-10-b ruling 8; GDPR Article 7(3): withdrawing is as easy as giving).
 *
 * Shows the same explanation the first-message dialog shows (see-then-grant), the answer
 * on record with its date, and one button to switch it: "Withdraw my consent" after an
 * agreement, "I agree" after Not now, both before any answer. Every change is recorded
 * with the wording id, exactly as the dialog records it. A failed change leaves the
 * recorded answer on screen and says nothing changed.
 */
export function SensitiveDataConsentCard() {
  const t = useTranslations("sensitiveData");
  const format = useFormatter();
  const api = useApi();
  const [profile, setProfile] = useState<Profile | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const loaded = await unwrap(await api.GET("/v1/me/profile"));
        if (active) setProfile(loaded);
      } catch {
        // No profile, no card: a control that cannot show what is on record would mislead.
      }
    })();
    return () => {
      active = false;
    };
  }, [api]);

  // An answer recorded elsewhere in this session (the first-message dialog) shows here at
  // once, and so does this card's own: both publish what the api recorded.
  useEffect(
    () =>
      subscribeSensitiveDataAnswer((record) =>
        setProfile((current) =>
          current === null
            ? current
            : {
                ...current,
                sensitive_data_consent: record.sensitive_data_consent ?? null,
                sensitive_data_consent_at:
                  record.sensitive_data_consent_at ?? null,
                sensitive_data_consent_version:
                  record.sensitive_data_consent_version ?? null,
              },
        ),
      ),
    [],
  );

  const answer = useCallback(
    async (choice: SensitiveDataChoice) => {
      setBusy(true);
      setError(null);
      try {
        const updated = await unwrap(
          await api.PUT("/v1/me/sensitive-data-consent", {
            body: { choice, wording_version: SENSITIVE_DATA_CONSENT_VERSION },
          }),
        );
        setProfile(updated);
        publishSensitiveDataAnswer(updated);
      } catch {
        setError(t("saveFailed"));
      } finally {
        setBusy(false);
      }
    },
    [api, t],
  );

  if (profile === null) return null;

  const choice = profile.sensitive_data_consent ?? null;
  const at = profile.sensitive_data_consent_at;
  const date = at ? format.dateTime(new Date(at), { dateStyle: "long" }) : "";
  const status =
    choice === "agreed"
      ? t("statusAgreed", { date })
      : choice === "declined"
        ? t("statusDeclined", { date })
        : t("statusNone");

  return (
    <Card
      className="p-6"
      data-slot="sensitive-data-card"
      data-choice={choice ?? "none"}
    >
      <h2 className="type-caption font-mono uppercase text-muted-foreground">
        {t("settingsLabel")}
      </h2>
      <div className="mt-3 max-w-prose">
        <SensitiveDataExplainer />
      </div>
      <p className="type-body mt-3" data-slot="sensitive-data-status">
        {status}
      </p>
      <div className="mt-3 flex flex-wrap gap-2">
        {choice === "agreed" ? (
          <Button
            variant="outline"
            disabled={busy}
            onClick={() => answer("declined")}
          >
            {t("withdraw")}
          </Button>
        ) : (
          <Button disabled={busy} onClick={() => answer("agreed")}>
            {t("agree")}
          </Button>
        )}
        {choice === null ? (
          <Button
            variant="outline"
            disabled={busy}
            onClick={() => answer("declined")}
          >
            {t("notNow")}
          </Button>
        ) : null}
      </div>
      {error !== null ? (
        <p
          className="type-caption mt-3"
          role="alert"
          data-slot="sensitive-data-card-error"
        >
          {error}
        </p>
      ) : null}
    </Card>
  );
}
