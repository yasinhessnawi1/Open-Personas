"use client";

import { Dialog } from "@base-ui/react/dialog";
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { unwrap } from "@/lib/api/client";
import { useApi } from "@/lib/api/use-api";
import {
  needsSensitiveDataAnswer,
  SENSITIVE_DATA_CONSENT_VERSION,
  type SensitiveDataChoice,
} from "@/lib/sensitive-data-consent";
import { SensitiveDataExplainer } from "./sensitive-data-explainer";

/**
 * The one-time sensitive-data question, asked before the first message (D-OWNER-12-10-b,
 * ruling 8; GDPR Article 9(2)(a)).
 *
 * Mounted once in the app shell (cloud edition). It reads the profile and opens only when
 * there is no answer yet, or the answer was given to older wording. See-then-grant: the
 * explanation (what, why, how to delete, and what "Not now" means) is the dialog's body,
 * and both buttons sit below it. Either answer is recorded with the wording id and closes
 * the dialog; "Not now" lets the user chat as before. It does not close on Escape or a
 * backdrop click, because an answer is what it is waiting for, and both answers are one
 * click. A failed profile read keeps it closed: the app is never locked behind a modal it
 * cannot resolve, and it asks again on the next load.
 *
 * Only the web asks. The api never gates a turn on the answer, so connector channels
 * (Telegram and the rest) never block on it.
 */
export function SensitiveDataConsentDialog() {
  const t = useTranslations("sensitiveData");
  const api = useApi();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const profile = await unwrap(await api.GET("/v1/me/profile"));
        if (active && needsSensitiveDataAnswer(profile)) setOpen(true);
      } catch {
        // Fail open for the app, not for consent: nothing is recorded, so the next load
        // asks again.
      }
    })();
    return () => {
      active = false;
    };
  }, [api]);

  const answer = useCallback(
    async (choice: SensitiveDataChoice) => {
      setBusy(true);
      setError(null);
      try {
        await unwrap(
          await api.PUT("/v1/me/sensitive-data-consent", {
            body: { choice, wording_version: SENSITIVE_DATA_CONSENT_VERSION },
          }),
        );
        setOpen(false);
      } catch {
        setError(t("saveFailed"));
      } finally {
        setBusy(false);
      }
    },
    [api, t],
  );

  return (
    <Dialog.Root
      open={open}
      // Only an answer closes it: Escape and the backdrop are ignored on purpose.
      onOpenChange={() => {}}
    >
      <Dialog.Portal>
        <Dialog.Backdrop className="fixed inset-0 z-[70] bg-black/40 supports-backdrop-filter:backdrop-blur-xs" />
        <Dialog.Popup
          data-slot="sensitive-data-dialog"
          className="-translate-x-1/2 -translate-y-1/2 fixed top-1/2 left-1/2 z-[70] flex max-h-[85vh] w-[min(32rem,calc(100vw-2rem))] flex-col gap-3 overflow-y-auto rounded-xl border bg-popover bg-clip-padding p-5 text-popover-foreground shadow-[var(--elevation-3)]"
        >
          <Dialog.Title className="font-heading font-medium text-base text-foreground">
            {t("dialogTitle")}
          </Dialog.Title>
          <Dialog.Description render={<div />}>
            <SensitiveDataExplainer withNotNowNote />
          </Dialog.Description>
          {error !== null ? (
            <p className="text-sm" data-slot="sensitive-data-error">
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
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
