/**
 * Spec HG0: which 3D figure stands for a persona.
 *
 * A closed list, the same one as `PersonaHologram.figure` in persona-core. The
 * choice is read from what the persona's record says and never from its name.
 */
import type { PersonaDoc } from "@/lib/persona-draft";
import {
  asRecord,
  type HologramDesign,
  readDesign,
  storedDesign,
} from "./design";
import { type HologramLook, readLook } from "./look";

export const HOLOGRAM_FIGURES = ["person", "robot", "oak", "star"] as const;
export type LibraryFigure = (typeof HOLOGRAM_FIGURES)[number];
export type HologramFigure = LibraryFigure | "human" | "made";

/** What to draw: a figure from the library, a person somebody put together, or the
 * one made for this persona. */
export type Hologram =
  | { figure: LibraryFigure }
  | { figure: "human"; look: HologramLook }
  | { figure: "made"; design: HologramDesign };

/** The figure nobody has to agree with: it claims nothing about the persona. */
export const NEUTRAL_FIGURE: LibraryFigure = "star";

/** The hologram stored in `value`, or `null` when it holds none we can draw. */
export function readHologram(value: unknown): Hologram | null {
  const { figure, design, look } = asRecord(value);
  if (figure === "made") {
    const made = readDesign(design);
    return made && { figure, design: made };
  }
  if (figure === "human") {
    const human = readLook(look);
    return human && { figure, look: human };
  }
  const id = HOLOGRAM_FIGURES.find((known) => known === figure);
  return id ? { figure: id } : null;
}

/** The hologram the persona's record names, or `null` when nobody has chosen. */
export function chosenHologram(doc: PersonaDoc): Hologram | null {
  return readHologram(asRecord(doc.identity).hologram);
}

/** The hologram to draw. The library has one person so far, a woman, so "a
 * person" alone is not enough to use her: that would state a gender the record
 * does not. */
export function hologramFor(doc: PersonaDoc): Hologram {
  const chosen = chosenHologram(doc);
  if (chosen) return chosen;
  const presentation = asRecord(asRecord(doc.identity).presentation);
  return presentation.form === "human" && presentation.presents === "feminine"
    ? { figure: "person" }
    : { figure: NEUTRAL_FIGURE };
}

/** A new doc with the hologram set; `null` goes back to the automatic choice. */
export function writeHologram(
  doc: PersonaDoc,
  hologram: Hologram | null,
): PersonaDoc {
  const { hologram: _old, ...identity } = asRecord(doc.identity);
  if (!hologram) return { ...doc, identity };
  const stored =
    hologram.figure === "made"
      ? { figure: hologram.figure, design: storedDesign(hologram.design) }
      : hologram;
  return { ...doc, identity: { ...identity, hologram: stored } };
}
