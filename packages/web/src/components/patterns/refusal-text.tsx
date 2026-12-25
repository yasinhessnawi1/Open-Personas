"use client";

import Link from "next/link";
import { useTranslations } from "next-intl";

const PAGES = {
  billing: "/settings/billing",
  tasks: "/activity/tasks",
  personas: "/personas",
} as const;

/** Words for the person and the page that helps: a refusal of the API (`Refusal`), or an
 * outcome the app words itself. */
export interface Notice {
  message: string;
  see?: keyof typeof PAGES;
}

/**
 * The words of a refusal (R9-430) and a link to the page that helps. It opens in a new
 * tab, so the text or draft on this page is still there afterwards.
 */
export function RefusalText({ refusal }: { refusal: Notice }) {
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
