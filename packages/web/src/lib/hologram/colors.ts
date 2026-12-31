/**
 * Spec HG0: the light a hologram is made of.
 *
 * Every persona has its identity colour. Skin, hair and clothes are three lights,
 * so a face stands out from the hair around it, and the hair has a second colour,
 * so two personas with the same identity colour still differ. All are picked by
 * how bright they look, or a violet figure would be much darker than a green one.
 */
import { oklchToSrgb } from "@/lib/contrast";
import { derivePersonaIdentityColor } from "@/lib/persona-identity";

export type Tone = "skin" | "hair" | "cloth";
type Rgb = readonly [number, number, number];
export interface Light {
  /** The light itself. */
  tint: Rgb;
  /** The light at the edges, near white. */
  edge: Rgb;
}
export type HologramColors = Readonly<Record<Tone, Light>>;

/** How far round the colour wheel the hair is from the identity colour. */
const HAIR_TURNS = [55, 120, 180, 240, 305] as const;

function light(h: number, l: number, c: number): Light {
  const rgb = (at: number, much: number): Rgb => {
    const { r, g, b } = oklchToSrgb({ l: at, c: much, h });
    const inside = (v: number) => Math.min(1, Math.max(0, v));
    return [inside(r), inside(g), inside(b)];
  };
  return { tint: rgb(l, c), edge: rgb(0.96, c * 0.3) };
}

/** Another number for the same persona on every visit, apart from its colour. */
function second(id: string): number {
  let sum = 7;
  for (const sign of id) sum = (Math.imul(sum, 31) + sign.charCodeAt(0)) >>> 0;
  return sum;
}

export function hologramColors(personaId: string): HologramColors {
  const { h } = derivePersonaIdentityColor({ id: personaId });
  const turn = HAIR_TURNS[second(personaId) % HAIR_TURNS.length];
  return {
    skin: light(h, 0.9, 0.075),
    hair: light((h + turn) % 360, 0.76, 0.13),
    cloth: light(h, 0.7, 0.17),
  };
}
