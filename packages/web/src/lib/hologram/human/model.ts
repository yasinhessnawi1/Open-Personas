/**
 * The head every `human` figure is made from: Google's GNM Head v4 (Apache-2.0),
 * packed for the browser (public/holograms/README.md). Lengths are metres.
 */
import { type PackedArray, readPacked, sharedFile } from "./packed";

/** Which part of the head a point belongs to. */
export const PART = {
  skin: 0,
  mouth: 1,
  gums: 2,
  teeth: 3,
  tongue: 4,
  eye: 5,
  iris: 6,
  pupil: 7,
} as const;
/** Points under this height are the model's own shoulders. */
const NECK_END = 0.085;
const NECK_WIDE = 0.17;
const NECK_REACH = 0.095;

export interface HeadModel {
  /** The average head. */
  base: Float32Array;
  index: Uint16Array;
  /** The same without the model's shoulders, which the clothes replace. */
  shown: Uint16Array;
  part: Uint8Array;
  /** What each of the 32 numbers of a face moves. */
  who: Int8Array;
  whoScale: number[];
  /** What each face shape moves. */
  face: Int8Array;
  faceScale: number[];
  shapes: string[];
}

export const smooth = (x: number, from: number, to: number) => {
  const t = Math.min(1, Math.max(0, (x - from) / (to - from)));
  return t * t * (3 - 2 * t);
};
export const mix = (a: number, b: number, t: number) => a + (b - a) * t;

interface Header {
  base: PackedArray;
  index: PackedArray;
  part: PackedArray;
  who: PackedArray & { scale: number[] };
  face: PackedArray & { scale: number[]; names: string[] };
}

function withoutShoulders(base: Float32Array, index: Uint16Array): Uint16Array {
  const hidden = (i: number) => {
    const [x, y, z] = [base[i * 3], base[i * 3 + 1], base[i * 3 + 2]];
    return y < NECK_END || (y < NECK_WIDE && Math.hypot(x, z) > NECK_REACH);
  };
  const kept: number[] = [];
  for (let t = 0; t < index.length; t += 3) {
    const corners = [index[t], index[t + 1], index[t + 2]];
    if (!corners.some(hidden)) kept.push(...corners);
  }
  return new Uint16Array(kept);
}

export function readModel(file: ArrayBuffer): HeadModel {
  const { header, get } = readPacked<Header>(file);
  const base = Float32Array.from(get(header.base), (v) => (v / 32767) * 0.5);
  const index = get(header.index) as Uint16Array;
  return {
    base,
    index,
    shown: withoutShoulders(base, index),
    part: get(header.part) as Uint8Array,
    who: get(header.who) as Int8Array,
    whoScale: header.who.scale,
    face: get(header.face) as Int8Array,
    faceScale: header.face.scale,
    shapes: header.face.names,
  };
}

export const loadModel = sharedFile("/holograms/head-2.bin", readModel);

/** The points of one person's head. */
export function headPoints(model: HeadModel, face: number[]): Float32Array {
  const points = model.base.slice();
  const n = points.length;
  face.forEach((amount, k) => {
    const scale = (amount * model.whoScale[k]) / 127;
    if (scale === 0) return;
    for (let i = 0; i < n; i++) points[i] += model.who[k * n + i] * scale;
  });
  return points;
}

/** Where hair grows, 0 to 1, for a point of the average head: high over the
 * forehead, down past the temples, over the ear and to the neck. */
export function scalp(x: number, y: number, z: number): number {
  const front = 0.352 - smooth(Math.abs(x), 0.02, 0.066) * 0.022;
  let line = mix(0.215, 0.31, smooth(z, -0.05, -0.012));
  if (z > 0.055) line = mix(0.318, front, smooth(z, 0.055, 0.088));
  else if (z > 0.022) line = 0.292 + smooth(z, 0.022, 0.055) * 0.026;
  else if (z > -0.012) line = 0.31;
  return smooth(y, line - 0.003, line + 0.005);
}
