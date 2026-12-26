"use client";

import { Sparkles } from "lucide-react";
import { useTranslations } from "next-intl";
import { type ReactNode, useState } from "react";
import { Button } from "@/components/ui/button";
import { HOLOGRAM_FIGURES, type Hologram } from "@/lib/hologram/figure";
import {
  HAIR_STYLES,
  type HologramLook,
  newFace,
  PEOPLE,
  sameLook,
  TOPS,
} from "@/lib/hologram/look";
import { cn } from "@/lib/utils";
import { HOLOGRAM_BACKDROP, HologramStill } from "./hologram-still";

/** Whether two choices are the same tile. */
function sameChoice(a: Hologram | null, b: Hologram | null): boolean {
  if (a?.figure === "human" && b?.figure === "human") {
    return sameLook(a.look, b.look);
  }
  return a?.figure === b?.figure;
}

/** A row of words to pick one from. */
function Choices<T extends string>({
  label,
  options,
  value,
  name,
  onPick,
}: {
  label: string;
  options: readonly T[];
  value: T;
  name: (option: T) => string;
  onPick: (option: T) => void;
}) {
  return (
    <fieldset className="flex flex-wrap gap-1.5">
      <legend className="mb-1.5 text-muted-foreground text-sm">{label}</legend>
      {options.map((option) => (
        <Button
          key={option}
          type="button"
          size="sm"
          variant={option === value ? "default" : "outline"}
          aria-pressed={option === value}
          onClick={() => onPick(option)}
        >
          {name(option)}
        </Button>
      ))}
    </fieldset>
  );
}

/** Change a person: another face, hair or top. */
function LookEditor({
  look,
  onChange,
}: {
  look: HologramLook;
  onChange: (look: HologramLook) => void;
}) {
  const t = useTranslations("hologram");
  return (
    <div className="flex flex-col gap-3">
      <Choices
        label={t("hair")}
        options={HAIR_STYLES}
        value={look.hair}
        name={(hair) => t(`hairStyles.${hair}`)}
        onPick={(hair) => onChange({ ...look, hair })}
      />
      <Choices
        label={t("top")}
        options={TOPS}
        value={look.top}
        name={(top) => t(`tops.${top}`)}
        onPick={(top) => onChange({ ...look, top })}
      />
      <Button
        type="button"
        size="sm"
        variant="outline"
        className="self-start"
        onClick={() => onChange({ ...look, face: newFace() })}
      >
        {t("newFace")}
      </Button>
    </div>
  );
}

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
  // A face made here cannot be made again, so its tile stays while others are
  // tried.
  const [own, setOwn] = useState<Hologram | null>(null);
  const [hadPerson, setHadPerson] = useState(false);
  if (value?.figure === "person" && !hadPerson) setHadPerson(true);
  if (
    value?.figure === "human" &&
    !sameChoice(value, own) &&
    !PEOPLE.some((look) => sameLook(look, value.look))
  ) {
    setOwn(value);
  }
  const tile = (
    key: string,
    name: string,
    hologram: Hologram | null,
    picture: ReactNode,
  ) => {
    const chosen = sameChoice(hologram, value);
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
  // The first person we had stays for the personas that have her.
  const library = HOLOGRAM_FIGURES.filter(
    (figure) => figure !== "person" || hadPerson,
  );
  const tiles = (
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
      {own ? tile("own", t("yourPerson"), own, still(own)) : null}
      {PEOPLE.map((look, i) => {
        const person: Hologram = { figure: "human", look };
        const name = t("personNumber", { number: i + 1 });
        return tile(`person-${i + 1}`, name, person, still(person));
      })}
      {library.map((figure) =>
        tile(figure, t(`figures.${figure}`), { figure }, still({ figure })),
      )}
    </fieldset>
  );
  return (
    <div className="flex flex-col gap-4">
      {tiles}
      {value?.figure === "human" ? (
        <LookEditor
          look={value.look}
          onChange={(look) => onChange({ figure: "human", look })}
        />
      ) : null}
    </div>
  );
}
