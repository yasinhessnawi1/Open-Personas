"use client";

import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { useEffect } from "react";
import { Spinner } from "@/components/patterns/loading";
import { JOIN_PATH, keepInvite, tokenFromHash } from "@/lib/persona-invite";

/**
 * The first stop of an invite link: takes the token out of the address (so it does not stay
 * in the browser history) and goes on to the page that asks, which needs a sign-in.
 */
export function OpenInvite() {
  const t = useTranslations("sharing");
  const router = useRouter();

  useEffect(() => {
    const token = tokenFromHash(window.location.hash);
    if (token) keepInvite(token);
    window.history.replaceState(null, "", window.location.pathname);
    router.replace(JOIN_PATH);
  }, [router]);

  return (
    <main className="grid min-h-dvh place-items-center p-6">
      <Spinner label={t("opening")} />
    </main>
  );
}
