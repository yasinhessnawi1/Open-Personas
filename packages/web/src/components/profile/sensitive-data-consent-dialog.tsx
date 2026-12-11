"use client";

import { AlertDialog } from "@base-ui/react/alert-dialog";
import { useTranslations } from "next-intl";
import { useCallback, useState } from "react";
import { Button } from "@/components/ui/button";
import { unwrap } from "@/lib/api/client";
import { useApi } from "@/lib/api/use-api";
import {
  publishSensitiveDataAnswer,
  SENSITIVE_DATA_CONSENT_VERSION,
  type SensitiveDataChoice,
} from "@/lib/sensitive-data-consent";
import { SensitiveDataExplainer } from "./sensitive-data-explainer";

/**
 * The one-time sensitive-data question (D-OWNER-12-10-b, ruling 8; GDPR Article 9(2)(a)).
 *
 * Opened by `SensitiveDataConsentGate`, which decides when to ask. See-then-grant: the
 * explanation (what, why, how to delete, and what "Not now" means) is the dialog's body, and
 * both buttons sit below it. Either answer is recorded with the wording id and published, and
 * the gate closes the dialog on that. An alert dialog: it does not close on Escape or a
 * backdrop click, because an answer is what it waits for, and both answers are one click. A
 * failed save keeps it open and is announced.
 */
export function SensitiveDataConsentDialog({
  open,
}: {
  readonly open: boolean;
}) {
  const t = useTranslations("sensitiveData");
  const api = useApi();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const answer = useCallback(
    async (choice: SensitiveDataChoice) => {
      setBusy(true);
      setError(null);
      try {
        const recorded = await unwrap(
          await api.PUT("/v1/me/sensitive-data-consent", {
            body: { choice, wording_version: SENSITIVE_DATA_CONSENT_VERSION },
          }),
        );
        publishSensitiveDataAnswer(recorded);
      } catch {
        setError(t("saveFailed"));
      } finally {
        setBusy(false);
      }
    },
    [api, t],
  );

  return (
    <AlertDialog.Root
      open={open}
      // Only an answer closes it: Escape and the backdrop are ignored on purpose.
      onOpenChange={() => {}}
    >
      <AlertDialog.Portal>
        <AlertDialog.Backdrop className="fixed inset-0 z-[70] bg-black/40 supports-backdrop-filter:backdrop-blur-xs" />
        <AlertDialog.Popup
          data-slot="sensitive-data-dialog"
          className="-translate-x-1/2 -translate-y-1/2 fixed top-1/2 left-1/2 z-[70] flex max-h-[85vh] w-[min(32rem,calc(100vw-2rem))] flex-col gap-3 overflow-y-auto rounded-xl border bg-popover bg-clip-padding p-5 text-popover-foreground shadow-[var(--elevation-3)]"
        >
          <AlertDialog.Title className="font-heading font-medium text-base text-foreground">
            {t("dialogTitle")}
          </AlertDialog.Title>
          <AlertDialog.Description render={<div />}>
            <SensitiveDataExplainer />
          </AlertDialog.Description>
          {error !== null ? (
            <p
              className="text-sm"
              role="alert"
              data-slot="sensitive-data-error"
            >
              {error}
            </p>
          ) : null}
          <div className="mt-2 flex justify-end gap-2">
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => answer("declined")}
            >
              {t("notNow")}
            </Button>
            <Button disabled={busy} onClick={() => answer("agreed")}>
              {t("agree")}
            </Button>
          </div>
        </AlertDialog.Popup>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  );
}
