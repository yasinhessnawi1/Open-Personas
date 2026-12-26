/**
 * The head every `human` figure is made from: Google's GNM Head v4 (Apache-2.0),
 * packed for the browser (public/holograms/README.md). Lengths are metres.
 */
const FILE = "/holograms/head.bin";
const LOAD_MS = 30_000;

/** Which part of the head a point belongs to. */
export const PART = {
  skin: 0,
  mouth: 1,
  gums: 2,
  teeth: 3,
  tongue: 4,
} as const;
/** Points under this height are the model's own shoulders. */
const NECK_END = 0.118;
const NECK_WIDE = 0.17;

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

const ARRAYS = {
  int16: Int16Array,
  uint16: Uint16Array,
  uint8: Uint8Array,
  int8: Int8Array,
};

function withoutShoulders(base: Float32Array, index: Uint16Array): Uint16Array {
  const hidden = (i: number) => {
    const [x, y, z] = [base[i * 3], base[i * 3 + 1], base[i * 3 + 2]];
    return y < NECK_END || (y < NECK_WIDE && Math.hypot(x, z / 1.5) > 0.07);
  };
  const kept: number[] = [];
  for (let t = 0; t < index.length; t += 3) {
    const corners = [index[t], index[t + 1], index[t + 2]];
    if (!corners.some(hidden)) kept.push(...corners);
  }
  return new Uint16Array(kept);
}

export function readModel(file: ArrayBuffer): HeadModel {
  const size = new DataView(file).getUint32(0, true);
  const header = JSON.parse(
    new TextDecoder().decode(new Uint8Array(file, 4, size)),
  );
  const get = (key: string) => {
    const { type, at, n } = header[key];
    const Kind = ARRAYS[type as keyof typeof ARRAYS];
    const start = 4 + size + at;
    return new Kind(file.slice(start, start + n * Kind.BYTES_PER_ELEMENT));
  };
  const base = Float32Array.from(get("base"), (v) => (v / 32767) * 0.5);
  const index = get("index") as Uint16Array;
  return {
    base,
    index,
    shown: withoutShoulders(base, index),
    part: get("part") as Uint8Array,
    who: get("who") as Int8Array,
    whoScale: header.who.scale,
    face: get("face") as Int8Array,
    faceScale: header.face.scale,
    shapes: header.face.names,
  };
}

let loading: Promise<HeadModel> | null = null;

/** The model, fetched once per visit: every person on a page shares it. So one
 * figure that goes away must not stop the download for the others. */
export function loadModel(): Promise<HeadModel> {
  loading ??= fetch(FILE, { signal: AbortSignal.timeout(LOAD_MS) })
    .then((response) => {
      if (!response.ok) throw new Error(`hologram head: ${response.status}`);
      return response.arrayBuffer();
    })
    .then(readModel)
    .catch((error) => {
      loading = null; // the next figure tries again
      throw error;
    });
  return loading;
}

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
