/**
 * Spec HG0: what a `human` figure looks like: a face as numbers, hair and a top.
 *
 * Someone picks it. Nothing here reads a name, a gender or an origin, and a face
 * cannot be made from a photo. The same limits are in `HologramLook` in
 * persona-core.
 */
import { asRecord } from "./design";

export const HAIR_STYLES = [
  "bald",
  "buzz",
  "short",
  "swept",
  "bob",
  "long",
  "curls",
  "bun",
] as const;
export type HairStyle = (typeof HAIR_STYLES)[number];

export const TOPS = ["round", "roll", "shirt", "hoodie"] as const;
export type Top = (typeof TOPS)[number];

export interface HologramLook {
  /** How far each of the model's 32 directions is from the average head. */
  face: number[];
  hair: HairStyle;
  top: Top;
  /** 1 is the average. */
  shoulders: number;
}

export const FACE_NUMBERS = 32;
const FACE_REACH = 3;
/** A new face stays closer to the average than the record allows. */
const NEW_FACE_REACH = 2.4;

/** Chance that repeats: the same seed gives the same numbers on every visit. */
export function chance(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) | 0;
    let t = Math.imul(state ^ (state >>> 15), 1 | state);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** A face nobody has: 32 numbers around the average. */
export function newFace(random: () => number = Math.random): number[] {
  return Array.from({ length: FACE_NUMBERS }, () => {
    const spread = Math.sqrt(-2 * Math.log(random() + 1e-9));
    const value = spread * Math.cos(2 * Math.PI * random()) * 1.15;
    const near = Math.min(NEW_FACE_REACH, Math.max(-NEW_FACE_REACH, value));
    return Math.round(near * 100) / 100;
  });
}

function preset(
  seed: number,
  hair: HairStyle,
  top: Top,
  shoulders = 1,
): HologramLook {
  return { face: newFace(chance(seed)), hair, top, shoulders };
}

/** People to start from. */
export const PEOPLE: readonly HologramLook[] = [
  preset(7, "long", "round"),
  preset(5, "short", "shirt", 1.05),
  preset(12, "curls", "roll", 0.95),
  preset(8, "buzz", "hoodie", 1.12),
  preset(22, "bob", "roll", 0.96),
  preset(23, "swept", "shirt"),
];

export function sameFace(a: HologramLook, b: HologramLook): boolean {
  return a.face.every((value, i) => value === b.face[i]);
}

export function sameLook(a: HologramLook, b: HologramLook): boolean {
  return (
    a.hair === b.hair &&
    a.top === b.top &&
    a.shoulders === b.shoulders &&
    sameFace(a, b)
  );
}

/** The look a record holds, or `null` when it holds none we can draw. */
export function readLook(value: unknown): HologramLook | null {
  const raw = asRecord(value);
  const hair = HAIR_STYLES.find((id) => id === raw.hair);
  const top = TOPS.find((id) => id === raw.top);
  const face = raw.face;
  if (!hair || !top || !Array.isArray(face) || face.length !== FACE_NUMBERS) {
    return null;
  }
  if (!face.every((v) => typeof v === "number" && Number.isFinite(v))) {
    return null;
  }
  const { shoulders } = raw;
  return {
    face: face.map((v: number) =>
      Math.min(FACE_REACH, Math.max(-FACE_REACH, v)),
    ),
    hair,
    top,
    shoulders:
      typeof shoulders === "number" && Number.isFinite(shoulders)
        ? Math.min(1.25, Math.max(0.8, shoulders))
        : 1,
  };
}
