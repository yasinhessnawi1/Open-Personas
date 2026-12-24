/**
 * Spec HG0: which 3D figure stands for a persona.
 *
 * A closed list, the same one as `PersonaHologram.figure` in persona-core. The
 * choice is read from what the persona's record says and never from its name.
 */
import type { PersonaDoc } from "@/lib/persona-draft";

export const HOLOGRAM_FIGURES = ["person", "robot", "oak", "star"] as const;
export type HologramFigure = (typeof HOLOGRAM_FIGURES)[number];

/** The figure nobody has to agree with: it claims nothing about the persona. */
export const NEUTRAL_FIGURE: HologramFigure = "star";

function asRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

/** The figure the persona's record names, or `null` when nobody has chosen. */
export function chosenFigure(doc: PersonaDoc): HologramFigure | null {
  const value = asRecord(asRecord(doc.identity).hologram).figure;
  return HOLOGRAM_FIGURES.find((figure) => figure === value) ?? null;
}

/** The figure to draw. The library has one person so far, a woman, so "a
 * person" alone is not enough to use her: that would state a gender the record
 * does not. */
export function figureFor(doc: PersonaDoc): HologramFigure {
  const chosen = chosenFigure(doc);
  if (chosen) return chosen;
  const presentation = asRecord(asRecord(doc.identity).presentation);
  return presentation.form === "human" && presentation.presents === "feminine"
    ? "person"
    : NEUTRAL_FIGURE;
}

/** A new doc with the figure set; `null` goes back to the automatic choice. */
export function writeFigure(
  doc: PersonaDoc,
  figure: HologramFigure | null,
): PersonaDoc {
  const { hologram: _old, ...identity } = asRecord(doc.identity);
  return {
    ...doc,
    identity: figure ? { ...identity, hologram: { figure } } : identity,
  };
}
