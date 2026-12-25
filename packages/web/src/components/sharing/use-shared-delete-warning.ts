"use client";

import { useFormatter, useTranslations } from "next-intl";
import { useCallback } from "react";
import { unwrap } from "@/lib/api/client";
import { useApi } from "@/lib/api/use-api";

/** More names than this read as a wall; the rest is a number. */
const NAMES = 5;

/**
 * What deleting a persona does to the people it is shared with, for the question before it.
 * Empty when nobody joined, so a persona that was never shared says nothing about sharing.
 * Asked at the moment of deleting: somebody may have joined since the page was opened.
 */
export function useSharedDeleteWarning(): (
  personaId: string,
) => Promise<string> {
  const t = useTranslations("sharing");
  const format = useFormatter();
  const api = useApi();

  return useCallback(
    async (personaId) => {
      try {
        const answer = await api.GET("/v1/personas/{persona_id}/share", {
          params: { path: { persona_id: personaId } },
        });
        if (answer.response.status === 404) return "";
        const members = (await unwrap(answer)).share?.members ?? [];
        if (members.length === 0) return "";
        const names = members.slice(0, NAMES).map((member) => member.name);
        const more = members.length - names.length;
        if (more > 0) names.push(t("moreMembers", { count: more }));
        return t("deleteEnds", { names: format.list(names) });
      } catch {
        return t("deleteMayEnd");
      }
    },
    [api, format, t],
  );
}
