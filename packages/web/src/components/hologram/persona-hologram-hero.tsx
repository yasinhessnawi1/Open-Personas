"use client";

import { Dialog } from "@base-ui/react/dialog";
import { Pencil, Sparkles } from "lucide-react";
import { useTranslations } from "next-intl";
import { PersonaAvatar } from "@/components/persona/persona-avatar";
import { Button } from "@/components/ui/button";
import type { Hologram } from "@/lib/hologram/figure";
import { cn } from "@/lib/utils";
import { HologramPicker } from "./hologram-picker";
import { PersonaHologram } from "./persona-hologram";
import { useMakeHologram } from "./use-make-hologram";
import { useTriedPeople } from "./use-tried-people";

/** The persona page's hologram, with the way to change it. */
export function PersonaHologramHero({
  personaId,
  name,
  hologram,
  made,
  pending,
  saving,
  onChange,
  onMade,
  className,
}: {
  personaId: string;
  name: string;
  hologram: Hologram;
  /** The one made for this persona, kept while another is chosen. */
  made: Hologram | null;
  pending: boolean;
  /** An edit is not stored yet. A new one is made from what is stored. */
  saving: boolean;
  /** The user picked another one. */
  onChange: (hologram: Hologram) => void;
  /** The server has made and stored a new one. */
  onMade: () => void;
  className?: string;
}) {
  const t = useTranslations("hologram");
  const { making, problem, make } = useMakeHologram({
    personaId,
    pending,
    onMade,
  });
  const tried = useTriedPeople(hologram);
  const what =
    (hologram.figure === "made"
      ? hologram.design.name
      : t(`figures.${hologram.figure}`)) || t("madeForIt");
  const problemText = problem ? t(`problems.${problem}`) : null;
  return (
    <div className={cn("relative", className)}>
      <PersonaHologram
        personaId={personaId}
        hologram={hologram}
        label={t("label", { name, figure: what })}
        state={making ? "thinking" : "listening"}
        body="whole"
        fallback={<PersonaAvatar size="lg" persona={{ id: personaId, name }} />}
        className="size-full"
      />
      <output className="absolute inset-x-2 top-2 rounded-lg bg-card px-3 py-2 text-sm empty:hidden">
        {problemText}
      </output>
      <Dialog.Root>
        <Dialog.Trigger
          render={
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="absolute right-2 bottom-2 gap-1.5"
            >
              <Pencil className="size-3.5" aria-hidden="true" />
              {making ? t("making") : t("change")}
            </Button>
          }
        />
        <Dialog.Portal>
          <Dialog.Backdrop className="fixed inset-0 z-50 bg-black/30 transition-opacity duration-[var(--motion-duration-fast)] data-ending-style:opacity-0 data-starting-style:opacity-0 supports-backdrop-filter:backdrop-blur-xs" />
          <Dialog.Popup className="-translate-x-1/2 -translate-y-1/2 fixed top-1/2 left-1/2 z-50 flex max-h-[calc(100svh-2rem)] w-[min(36rem,calc(100vw-2rem))] flex-col gap-4 overflow-y-auto rounded-2xl border border-border bg-card p-6 shadow-xl outline-none">
            <Dialog.Title className="font-heading font-semibold text-lg">
              {t("title", { name })}
            </Dialog.Title>
            <div className="flex flex-wrap items-center gap-3 rounded-xl border p-3">
              <p className="min-w-48 flex-1 text-muted-foreground text-sm">
                {t("makeHint")}
              </p>
              <Button
                type="button"
                className="gap-1.5"
                disabled={making || saving}
                onClick={() => void make()}
              >
                <Sparkles
                  className={cn("size-4", making && "animate-pulse")}
                  aria-hidden="true"
                />
                {making ? t("making") : made ? t("makeAnother") : t("make")}
              </Button>
            </div>
            {problemText ? (
              // The page's own message is out of reach while this dialog is open.
              <p role="alert" className="text-destructive text-sm">
                {problemText}
              </p>
            ) : null}
            <HologramPicker
              personaId={personaId}
              made={made}
              tried={tried}
              value={hologram}
              onChange={(next) => next && onChange(next)}
            />
            <Dialog.Close
              render={
                <Button type="button" variant="outline">
                  {t("done")}
                </Button>
              }
            />
          </Dialog.Popup>
        </Dialog.Portal>
      </Dialog.Root>
    </div>
  );
}
