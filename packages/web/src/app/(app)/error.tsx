"use client";

/**
 * R9-430: a signed-in page that fails. The shell is the layout above this boundary, so the
 * menu, the bell and the account stay, and one failed page never replaces the whole app.
 *
 * `unstable_retry` asks the server for the page again. `reset` would only draw the same
 * failed answer once more.
 */
import { useTranslations } from "next-intl";
import { useEffect } from "react";
import { PageBody } from "@/components/layout";
import { ErrorState } from "@/components/patterns/error-state";
import { Button } from "@/components/ui/button";

export default function AppError({
  error,
  unstable_retry,
}: {
  error: Error & { digest?: string };
  unstable_retry: () => void;
}) {
  const t = useTranslations("appError");
  useEffect(() => {
    // The digest links this to the server's own log line in production.
    console.error("App page error boundary:", error);
  }, [error]);

  return (
    <PageBody width="narrow">
      <div role="alert">
        <ErrorState
          status="default"
          copy={{
            title: t("title"),
            description: t("body"),
            action: (
              <Button type="button" onClick={unstable_retry}>
                {t("retry")}
              </Button>
            ),
          }}
        />
      </div>
    </PageBody>
  );
}
