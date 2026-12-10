"use client";

import { useTranslations } from "next-intl";

/**
 * What the user consents to, in plain words (D-OWNER-12-10-b, ruling 8): what sensitive
 * data is, why personas process it, and how to delete it. One component for the dialog
 * and the Settings card, so the text seen before either grant is the same text, the one
 * `SENSITIVE_DATA_CONSENT_VERSION` names.
 */
export function SensitiveDataExplainer({
  withNotNowNote = false,
}: {
  /** The dialog adds what "Not now" means; Settings states it in the status line. */
  readonly withNotNowNote?: boolean;
}) {
  const t = useTranslations("sensitiveData");
  return (
    <div
      className="flex flex-col gap-2 text-muted-foreground text-sm"
      data-slot="sensitive-data-explainer"
    >
      <p>{t("what")}</p>
      <p>{t("why")}</p>
      <p>{t("delete")}</p>
      {withNotNowNote ? <p>{t("notNowNote")}</p> : null}
    </div>
  );
}
