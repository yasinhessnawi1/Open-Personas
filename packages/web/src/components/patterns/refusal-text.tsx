"use client";

import Link from "next/link";
import { useTranslations } from "next-intl";
import type { Refusal } from "@/lib/refusal";

const PAGES = {
  billing: "/settings/billing",
  tasks: "/activity/tasks",
  personas: "/personas",
} as const;

/**
 * The words of a refusal (R9-430) and a link to the page that helps. It opens in a new
 * tab, so the text or draft on this page is still there afterwards.
 */
export function RefusalText({ refusal }: { refusal: Refusal }) {
  const t = useTranslations("refusal");
  return (
    <>
      {refusal.message}
      {refusal.see ? (
        <>
          {" "}
          <Link
            href={PAGES[refusal.see]}
            target="_blank"
            className="font-medium underline underline-offset-4"
          >
            {t(refusal.see)}
          </Link>
        </>
      ) : null}
    </>
  );
}
