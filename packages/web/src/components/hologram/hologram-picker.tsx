"use client";

import { Sparkles } from "lucide-react";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import { HOLOGRAM_FIGURES, type Hologram } from "@/lib/hologram/figure";
import { cn } from "@/lib/utils";
import { HOLOGRAM_BACKDROP, HologramStill } from "./hologram-still";

/** Pictures of the holograms a persona can have, to choose one. */
export function HologramPicker({
  personaId,
  made,
  value,
  onChange,
  allowAutomatic = false,
}: {
  /** Gives the pictures the persona's colour. */
  personaId: string;
  /** The one made for this persona, when there is one. */
  made: Hologram | null;
  value: Hologram | null;
  onChange: (hologram: Hologram | null) => void;
  /** Before a persona exists: leave it open, and one is made for it. */
  allowAutomatic?: boolean;
}) {
  const t = useTranslations("hologram");
  const tile = (
    key: string,
    name: string,
    hologram: Hologram | null,
    picture: ReactNode,
  ) => {
    const chosen =
      hologram?.figure === value?.figure && (hologram !== null || !value);
    return (
      <button
        key={key}
        type="button"
        aria-pressed={chosen}
        onClick={() => onChange(hologram)}
        className={cn(
          "flex flex-col gap-1.5 rounded-xl p-1 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring",
          chosen ? "ring-2 ring-foreground" : "hover:bg-accent",
        )}
      >
        {picture}
        <span className="truncate px-1 pb-1 text-sm">{name}</span>
      </button>
    );
  };
  const still = (hologram: Hologram) => (
    <HologramStill
      personaId={personaId}
      hologram={hologram}
      label=""
      className="aspect-square w-full rounded-lg"
      fallback={
        <span
          className={cn("aspect-square w-full rounded-lg", HOLOGRAM_BACKDROP)}
        />
      }
    />
  );
  return (
    <fieldset className="grid grid-cols-3 gap-2 sm:grid-cols-5">
      <legend className="sr-only">{t("choose")}</legend>
      {allowAutomatic
        ? tile(
            "auto",
            t("automatic"),
            null,
            <span className="grid aspect-square w-full place-items-center rounded-lg border border-dashed text-muted-foreground">
              <Sparkles className="size-6" aria-hidden="true" />
            </span>,
          )
        : null}
      {made
        ? tile(
            "made",
            (made.figure === "made" && made.design.name) || t("madeForIt"),
            made,
            still(made),
          )
        : null}
      {HOLOGRAM_FIGURES.map((figure) =>
        tile(figure, t(`figures.${figure}`), { figure }, still({ figure })),
      )}
    </fieldset>
  );
}
