"use client";

import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { useEffect, useState } from "react";
import { EpisodicManagerModal } from "@/components/memory/episodic-manager-modal";
import { useConfirm } from "@/components/providers/confirm-provider";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { unwrap } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import { useApi } from "@/lib/api/use-api";
import { inviteWaiting, JOIN_PATH } from "@/lib/persona-invite";

export type SharedPersona = components["schemas"]["SharedPersonaOut"];

/**
 * The personas other people shared with this person, also the ones that ended: what they told
 * those is still theirs, and this is where they read and delete it. A copy has no page, chat
 * or call here because the api refuses all of them.
 */
export function SharedWithYou({
  personas: initial,
}: {
  readonly personas: readonly SharedPersona[];
}) {
  const t = useTranslations("sharing");
  const api = useApi();
  const router = useRouter();
  const confirm = useConfirm();
  const [personas, setPersonas] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState(false);

  // Signing in from an invite link lands on the personas page; go on to the question.
  useEffect(() => {
    if (inviteWaiting()) router.replace(JOIN_PATH);
  }, [router]);

  async function end(persona: SharedPersona, how: "leave" | "delete") {
    const { name } = persona;
    const ok = await confirm({
      title: t(how === "leave" ? "leaveTitle" : "deleteTitle", { name }),
      description: t(how === "leave" ? "leaveBody" : "deleteBody", { name }),
      confirmLabel: t(how),
      tone: "danger",
    });
    if (!ok) return;
    setBusy(true);
    setProblem(false);
    const params = { path: { persona_id: persona.id } };
    try {
      if (how === "leave") {
        await unwrap(
          await api.DELETE("/v1/shared-personas/{persona_id}/membership", {
            params,
          }),
        );
        setPersonas((all) =>
          all.map((p) =>
            p.id === persona.id ? { ...p, active: false, shared_by: null } : p,
          ),
        );
      } else {
        await unwrap(await api.DELETE("/v1/personas/{persona_id}", { params }));
        setPersonas((all) => all.filter((p) => p.id !== persona.id));
      }
    } catch {
      setProblem(true);
    } finally {
      setBusy(false);
    }
  }

  if (personas.length === 0) return null;

  return (
    <section className="mt-10" data-slot="shared-with-you">
      <h2 className="type-heading">{t("withYou")}</h2>
      <p className="type-ui mt-1 mb-4 text-muted-foreground">
        {t("explainWhere")}
      </p>
      {problem ? (
        <p role="alert" className="mb-3 type-ui text-destructive">
          {t("tryAgain")}
        </p>
      ) : null}
      <ul className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {personas.map((persona) => (
          <li key={persona.id}>
            <Card className="flex h-full flex-col gap-3 p-4">
              <div className="min-w-0">
                <h3 className="truncate font-heading font-semibold text-lg">
                  {persona.name}
                </h3>
                <p className="truncate text-muted-foreground text-sm">
                  {persona.role}
                </p>
              </div>
              <p className="flex-1 text-sm">
                {persona.active
                  ? t("sharedBy", { owner: persona.shared_by ?? "" })
                  : t("ended")}
              </p>
              <div className="flex flex-wrap gap-2">
                <EpisodicManagerModal
                  personas={[{ id: persona.id, name: persona.name }]}
                  trigger={
                    <Button variant="outline" size="sm">
                      {t("memories")}
                    </Button>
                  }
                />
                {persona.active ? (
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={busy}
                    onClick={() => void end(persona, "leave")}
                  >
                    {t("leave")}
                  </Button>
                ) : null}
                <Button
                  variant="destructive"
                  size="sm"
                  disabled={busy}
                  onClick={() => void end(persona, "delete")}
                >
                  {t("delete")}
                </Button>
              </div>
            </Card>
          </li>
        ))}
      </ul>
    </section>
  );
}
