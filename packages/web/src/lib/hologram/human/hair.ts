import * as THREE from "three";
import { chance, type HairStyle } from "../look";
import { type HeadModel, mix, PART, scalp, smooth } from "./model";

type Point = [x: number, y: number, z: number];

interface Style {
  /** How many threads, how long (metres), and in how many steps. */
  count: number;
  length: number;
  steps: number;
  /** How far a thread stands off the skin where it starts. */
  lift: number;
  wide: number;
  /** Threads gather in this many locks, and how much at the tips (0 to 1). */
  locks?: number;
  gather?: number;
  /** How far a lock swings from side to side (metres), and how often. */
  wave?: number;
  waves?: number;
}

const STYLES: Record<Exclude<HairStyle, "bald">, Style> = {
  buzz: { count: 5200, length: 0.006, steps: 3, lift: 0.9, wide: 0.0007 },
  short: {
    count: 5200,
    length: 0.03,
    steps: 7,
    lift: 0.7,
    wide: 0.0011,
    locks: 420,
    gather: 0.55,
  },
  swept: {
    count: 5200,
    length: 0.085,
    steps: 13,
    lift: 0.8,
    wide: 0.0012,
    locks: 260,
    gather: 0.6,
  },
  bob: {
    count: 5200,
    length: 0.2,
    steps: 18,
    lift: 0.3,
    wide: 0.0013,
    locks: 170,
    gather: 0.6,
    wave: 0.003,
    waves: 1.2,
  },
  long: {
    count: 5600,
    length: 0.3,
    steps: 26,
    lift: 0.28,
    wide: 0.0014,
    locks: 150,
    gather: 0.72,
    wave: 0.008,
    waves: 2.4,
  },
  curls: {
    count: 3600,
    length: 0.075,
    steps: 22,
    lift: 0.85,
    wide: 0.0012,
    locks: 620,
    gather: 0.75,
  },
  bun: {
    count: 4200,
    length: 0.17,
    steps: 15,
    lift: 0.12,
    wide: 0.0011,
    locks: 220,
    gather: 0.35,
  },
};

/** Where the hair parts, and where a bun is tied. */
const PARTING = 0.022;
const KNOT: Point = [0, 0.345, -0.108];
const CENTRE: Point = [0, 0.3, 0.012];

/** Threads as flat ribbons; the material turns each one to the camera. */
class Ribbons {
  private readonly position: Float32Array;
  private readonly along: Float32Array;
  private readonly strand: Float32Array;
  private readonly index: Uint32Array;

  constructor(
    count: number,
    private readonly steps: number,
  ) {
    this.position = new Float32Array(count * steps * 6);
    this.along = new Float32Array(count * steps * 6);
    this.strand = new Float32Array(count * steps * 6);
    this.index = new Uint32Array(count * (steps - 1) * 6);
  }

  /** `tone` is how bright the thread is. */
  set(k: number, path: Float32Array, wide: number, tone: number): void {
    const last = this.steps - 1;
    for (let i = 0; i <= last; i++) {
      const from = Math.max(0, i - 1) * 3;
      const to = Math.min(last, i + 1) * 3;
      const t = i / last;
      for (let edge = 0; edge < 2; edge++) {
        const at = (k * this.steps + i) * 6 + edge * 3;
        for (let c = 0; c < 3; c++) {
          this.position[at + c] = path[i * 3 + c];
          this.along[at + c] = path[to + c] - path[from + c];
        }
        this.strand[at] = (edge ? 1 : -1) * wide * (1 - t * t * 0.75);
        this.strand[at + 1] = t;
        this.strand[at + 2] = tone;
      }
      if (i === last) continue;
      const o = (k * this.steps + i) * 2;
      this.index.set(
        [o, o + 1, o + 2, o + 1, o + 3, o + 2],
        (k * last + i) * 6,
      );
    }
  }

  geometry(): THREE.BufferGeometry {
    const geometry = new THREE.BufferGeometry();
    for (const name of ["position", "along", "strand"] as const) {
      geometry.setAttribute(name, new THREE.BufferAttribute(this[name], 3));
    }
    geometry.setIndex(new THREE.BufferAttribute(this.index, 1));
    return geometry;
  }
}

/** How far the head reaches in each direction, so hair stays outside it. */
function headReach(points: Float32Array, part: Uint8Array) {
  const [W, H] = [72, 36];
  let far = new Float32Array(W * H);
  const cell = (x: number, y: number, z: number) => {
    const r = Math.hypot(x, y, z) || 1e-6;
    const down = Math.acos(Math.max(-1, Math.min(1, y / r))) / Math.PI;
    return {
      u: ((Math.atan2(x, z) / Math.PI / 2 + 0.5) * W) % W,
      v: Math.min(H - 1.001, down * H),
      r,
    };
  };
  const from = (x: number, y: number, z: number) =>
    cell(x - CENTRE[0], y - CENTRE[1], z - CENTRE[2]);
  for (let i = 0; i < part.length; i++) {
    if (part[i] !== PART.skin || points[i * 3 + 1] < 0.17) continue;
    const { u, v, r } = from(
      points[i * 3],
      points[i * 3 + 1],
      points[i * 3 + 2],
    );
    const k = Math.floor(v) * W + Math.floor(u);
    far[k] = Math.max(far[k], r);
  }
  const at = (grid: Float32Array, u: number, v: number) =>
    grid[Math.min(H - 1, Math.max(0, v)) * W + ((u + W) % W)];
  // Directions no point fell into take the value of their neighbours.
  for (let round = 0; round < 6; round++) {
    const filled = far.slice();
    for (let v = 0; v < H; v++) {
      for (let u = 0; u < W; u++) {
        if (far[v * W + u]) continue;
        const near = [
          at(far, u + 1, v),
          at(far, u - 1, v),
          at(far, u, v + 1),
          at(far, u, v - 1),
        ].filter(Boolean);
        if (near.length === 0) continue;
        filled[v * W + u] = near.reduce((a, b) => a + b) / near.length;
      }
    }
    far = filled;
  }
  return (x: number, y: number, z: number) => {
    const { u, v, r } = from(x, y, z);
    const [a, b] = [Math.floor(u), Math.floor(v)];
    const row = (line: number) =>
      mix(at(far, a, line), at(far, a + 1, line), u - a);
    return { limit: mix(row(b), row(b + 1), v - b), r };
  };
}

interface Root {
  at: Point;
  normal: Point;
  /** Height and depth on the average head, which say where on the head it is. */
  height: number;
  depth: number;
}

/** Picks places on the scalp, evenly over its area. */
function rootPicker(
  { base, index, part }: HeadModel,
  points: Float32Array,
  normals: Float32Array,
  random: () => number,
): () => Root {
  const faces: number[] = [];
  const area: number[] = [];
  let total = 0;
  const corner = (from: Float32Array, i: number) =>
    new THREE.Vector3().fromArray(from, index[i] * 3);
  for (let t = 0; t < index.length; t += 3) {
    if (part[index[t]] !== PART.skin || base[index[t] * 3 + 1] < 0.2) continue;
    const middle = corner(base, t)
      .add(corner(base, t + 1))
      .add(corner(base, t + 2))
      .divideScalar(3);
    if (scalp(middle.x, middle.y, middle.z) < 0.5) continue;
    const a = corner(points, t);
    const one = corner(points, t + 1).sub(a);
    total += one.cross(corner(points, t + 2).sub(a)).length();
    area.push(total);
    faces.push(t);
  }
  return () => {
    const want = random() * total;
    let [low, high] = [0, area.length - 1];
    while (low < high) {
      const middle = (low + high) >> 1;
      if (area[middle] < want) low = middle + 1;
      else high = middle;
    }
    let [r1, r2] = [random(), random()];
    if (r1 + r2 > 1) [r1, r2] = [1 - r1, 1 - r2];
    const weights = [1 - r1 - r2, r1, r2];
    const blend = (from: Float32Array, c: number) =>
      weights.reduce(
        (sum, w, i) => sum + from[index[faces[low] + i] * 3 + c] * w,
        0,
      );
    const n = [0, 1, 2].map((c) => blend(normals, c));
    const size = Math.hypot(...n) || 1;
    return {
      at: [blend(points, 0), blend(points, 1), blend(points, 2)],
      normal: [n[0] / size, n[1] / size, n[2] / size],
      height: blend(base, 1),
      depth: blend(base, 2),
    };
  };
}

interface Growth {
  length: number;
  /** Where a thread wants to go once it has left the skin. */
  toward: Point;
  /** How strongly it falls. */
  fall: number;
  /** It first goes sideways, then only down. */
  parts: boolean;
}

function growth(style: HairStyle, root: Root, length: number): Growth {
  const { at, normal, height, depth } = root;
  const low = smooth(height, 0.33, 0.23);
  const front = smooth(depth, 0.02, 0.09);
  const top = smooth(height, 0.35, 0.39);
  const behind = smooth(-depth, -0.015, 0.03);
  const side = at[0] >= PARTING ? 1 : -1;
  switch (style) {
    case "short":
      return {
        length: length * mix(1, 0.3, low),
        toward: [
          0.55 * top + normal[0] * 0.5,
          mix(-0.7, 0.25, top),
          mix(-0.35, 0.3, top),
        ],
        fall: 0.35,
        parts: false,
      };
    case "swept":
      return {
        length: length * mix(1, 0.16, smooth(height, 0.365, 0.33)),
        // Up and back over the top, then down along the back of the head.
        toward: [-0.22, 0.12, -1],
        fall: mix(0.25, 0.9, smooth(-depth, -0.02, 0.05)),
        parts: false,
      };
    case "bob":
    case "long":
      return {
        length:
          style === "long"
            ? length
            : Math.max(
                0.03,
                (height - 0.205) * 1.28 + Math.abs(at[0] - PARTING) * 0.1,
              ),
        // The parting ends at the crown; behind it hair falls straight down.
        toward: [
          mix(side * 0.9, at[0] * 5, behind),
          -0.35,
          mix(mix(-0.3, -0.2, front), -0.9, behind),
        ],
        fall: 3,
        parts: true,
      };
    case "curls":
      return {
        length: length * mix(1, 0.62, low),
        toward: [normal[0] * 0.7, normal[1] * 0.7 - 0.1, normal[2] * 0.7],
        fall: 0.35,
        parts: false,
      };
    default:
      return {
        length,
        toward: [normal[0], normal[1] - 0.6, normal[2] + 0.3],
        fall: 0,
        parts: false,
      };
  }
}

/** Below the head, hair rests on the neck and the shoulders. */
function restOnBody([x, y, z]: Point, puff: number, step: number): Point {
  const r = Math.hypot(x, (z - 0.004) * 1.05);
  const need = 0.074 + puff + smooth(0.2 - y, 0.02, 0.09) * 0.03;
  const push = r < need ? need / r : 1;
  let depth = 0.004 + (z - 0.004) * push;
  const across = x * push;
  const roof = 0.145 - smooth(Math.abs(across), 0.06, 0.2) * 0.055 + puff;
  if (y < roof && Math.abs(depth) < 0.075 && Math.abs(across) > 0.075) {
    depth += (depth >= 0.01 ? 1 : -1) * step * 0.9;
  }
  if (depth > 0 && depth < 0.092 + puff && y < 0.12) {
    depth = mix(depth, 0.092 + puff, 0.35);
  }
  return [across, y, depth];
}

/** Long hair hangs beside the face, not in front of it. */
function clearOfFace([x, y, z]: Point, puff: number, side: number): Point {
  if (z <= 0.012 || y >= 0.352) return [x, y, z];
  const clear = smooth(0.352 - y, 0, 0.05) * (0.074 + puff * 0.7);
  return [
    Math.abs(x) < clear ? side * mix(Math.abs(x), clear, 0.8) : x,
    y,
    y < 0.33 && z > 0.062 ? mix(z, 0.062, 0.2) : z,
  ];
}

/** A thread of the knot itself, wound around a ball. */
function wind(path: Float32Array, steps: number, random: () => number): void {
  const around = random() * 2 * Math.PI;
  const tilt = Math.acos(random() * 2 - 1);
  const start = random() * 2 * Math.PI;
  const size = 0.031 + random() * 0.004;
  const one = [Math.cos(around), Math.sin(around), 0];
  const two = [
    -Math.sin(around) * Math.cos(tilt),
    Math.cos(around) * Math.cos(tilt),
    Math.sin(tilt),
  ];
  const middle = [KNOT[0], KNOT[1] + 0.012, KNOT[2] - 0.012];
  for (let i = 0; i < steps; i++) {
    const angle = start + (i / (steps - 1)) * 2.4;
    for (let c = 0; c < 3; c++) {
      path[i * 3 + c] =
        middle[c] +
        size * (one[c] * Math.cos(angle) + two[c] * Math.sin(angle));
    }
  }
}

function curl(path: Float32Array, steps: number, random: () => number): void {
  const start = random() * 2 * Math.PI;
  const size = 0.0075 + random() * 0.004;
  const turns = 3 + random() * 1.6;
  for (let i = 1; i < steps; i++) {
    const t = i / (steps - 1);
    const angle = start + t * turns * 2 * Math.PI;
    const wide = size * smooth(t, 0, 0.3);
    path[i * 3] += Math.cos(angle) * wide;
    path[i * 3 + 1] += Math.sin(angle + 1.3) * wide * 0.8;
    path[i * 3 + 2] += Math.sin(angle) * wide;
  }
}

/** What the threads of one lock share. */
interface Lock {
  root: Point;
  path: Float32Array;
  phase: number;
  stray: [number, number];
  tone: number;
  grown: number;
}

/** The lock whose root is closest. */
function closestLock(locks: Lock[], [x, y, z]: Point): Lock | null {
  let best: Lock | null = null;
  let near = Number.POSITIVE_INFINITY;
  for (const lock of locks) {
    const [a, b, c] = lock.root;
    const d = (a - x) ** 2 + (b - y) ** 2 + (c - z) ** 2;
    if (d < near) [best, near] = [lock, d];
  }
  return best;
}

/** Pulls a thread towards the middle of its lock, more at the tip. */
function gatherIn(path: Float32Array, lock: Lock, steps: number, much: number) {
  for (let i = 1; i < steps; i++) {
    const pull = much * smooth(i / (steps - 1), 0.05, 0.9);
    for (let c = i * 3; c < i * 3 + 3; c++) {
      path[c] = mix(path[c], lock.path[c], pull);
    }
  }
}

/** Swings a lock from side to side, around the head and a little outwards. */
function swing(
  path: Float32Array,
  steps: number,
  phase: number,
  { wave = 0, waves = 0 }: Style,
): void {
  for (let i = 1; i < steps; i++) {
    const t = i / (steps - 1);
    const [x, z] = [path[i * 3], path[i * 3 + 2] - CENTRE[2]];
    const r = Math.hypot(x, z) || 1;
    const angle = phase + t * waves * 2 * Math.PI;
    const size = wave * smooth(t, 0.15, 0.6);
    const [round, out] = [
      Math.sin(angle) * size,
      (0.5 + 0.5 * Math.cos(angle)) * size,
    ];
    path[i * 3] += (z * round + x * out) / r;
    path[i * 3 + 2] += (-x * round + z * out) / r;
  }
}

/** Hair as thin ribbons that grow from the scalp, fall, and stay off the head.
 * `detail` is the share of the threads to make. */
export function hair(
  model: HeadModel,
  points: Float32Array,
  normals: Float32Array,
  style: HairStyle,
  detail = 1,
): THREE.BufferGeometry | null {
  if (style === "bald") return null;
  const full = STYLES[style];
  const { length, steps, lift, gather = 0 } = full;
  // Fewer threads are wider, so they still cover the head.
  const count = Math.round(full.count * detail);
  const wide = full.wide / detail ** 0.7;
  const random = chance(7);
  const pickRoot = rootPicker(model, points, normals, random);
  const reach = headReach(points, model.part);
  const ribbons = new Ribbons(count, steps);
  const path = new Float32Array(steps * 3);
  const loose = style === "long" || style === "bob" ? 0.011 : 0.008;

  const clings = style === "long" || style === "bob" || style === "swept";
  /** Lets one thread grow from its root into `path`. */
  const letGrow = (
    root: Root,
    grown: number,
    stray: number[],
    puff: number,
  ) => {
    const grow = growth(style, root, length * grown);
    const side = root.at[0] >= PARTING ? 1 : -1;
    const step = grow.length / (steps - 1);
    let place = root.at;
    let way = root.normal.map((n) => n * lift) as Point;
    for (let i = 0; i < steps; i++) {
      const t = i / (steps - 1);
      path.set(place, i * 3);
      if (style === "bun") {
        // Pulled over the head to one knot; the length is whatever it takes.
        const share = 1 / Math.max(1, steps - 1 - i);
        place = place.map((v, c) => v + (KNOT[c] - v) * share) as Point;
      } else {
        const bend = 0.35 * Math.min(1, t * 2.2 + 0.15);
        // Once past the ears long hair only hangs.
        const hangs = style === "long" ? smooth(place[1], 0.31, 0.37) : 1;
        const sideways = grow.parts ? hangs * (1 - smooth(t, 0.12, 0.42)) : 1;
        const x = grow.toward[0];
        let [, y, z] = grow.toward;
        if (style === "swept") {
          // Over the crown it turns down along the back of the head.
          const over = smooth(-place[2], 0.0, 0.07);
          [y, z] = [mix(y, -1.5, over), mix(z, -0.25, over)];
        }
        way = [
          mix(way[0], x * sideways + stray[0], bend),
          mix(way[1], y - grow.fall * t * 2.2, bend),
          mix(way[2], z * sideways + stray[1], bend),
        ];
        const size = Math.hypot(...way) || 1;
        place = place.map((v, c) => v + (way[c] / size) * step) as Point;
      }
      if (style === "buzz") continue;
      if (grow.parts) place = clearOfFace(place, puff, side);
      if (place[1] <= 0.2) {
        place = restOnBody(place, puff, step);
        continue;
      }
      const { limit, r } = reach(...place);
      const need = limit + puff * smooth(t, 0, 0.35) + 0.0012;
      // Its own weight keeps falling hair close to the head; long hair leaves
      // it little by little below the ears.
      const free =
        style === "long" ? smooth(0.32 - place[1], 0, 0.12) * 0.07 : 0;
      const most = clings ? need + 0.01 + free : Number.POSITIVE_INFINITY;
      const want = r < need ? need : r > most ? mix(r, most, 0.5) : r;
      if (want !== r) {
        const next = place.map(
          (v, c) => CENTRE[c] + ((v - CENTRE[c]) * want) / r,
        ) as Point;
        // It goes on the way it lies now, not the way it was held back from.
        if (r > most)
          way = next.map((v, c) => (v - path[i * 3 + c]) / step) as Point;
        place = next;
      }
    }
  };

  const spread = style === "long" || style === "bob" ? 0.105 : 0.35;
  const astray = () => (random() - 0.5) * spread;
  const locks: Lock[] = [];
  const lockCount = Math.round((full.locks ?? 0) * detail ** 0.5);
  for (let k = 0; k < lockCount; k++) {
    const root = pickRoot();
    const lock: Lock = {
      root: root.at,
      path: new Float32Array(path.length),
      phase: random() * 2 * Math.PI,
      stray: [astray(), astray()],
      tone: 0.72 + random() * 0.5,
      grown: 0.84 + random() * 0.24,
    };
    letGrow(
      root,
      lock.grown,
      lock.stray,
      0.002 + loose * (0.3 + random() * 0.7),
    );
    lock.path.set(path);
    locks.push(lock);
  }

  for (let k = 0; k < count; k++) {
    const root = pickRoot();
    const lock = closestLock(locks, root.at);
    const under = random(); // 0 next to the skin, 1 on the outside
    const stray = [0, 1].map((c) => astray() * 0.5 + (lock?.stray[c] ?? 0));
    const grown = (lock?.grown ?? 0.93) * (0.9 + random() * 0.14);
    const puff = 0.002 + under * (style === "bun" ? 0.004 : loose);
    letGrow(root, grown, stray, puff);
    // A few threads stay out of their lock, as in real hair.
    const alone = random() < 0.08 ? 0.3 : 1;
    if (lock) gatherIn(path, lock, steps, gather * alone * mix(0.6, 1, under));
    if (style === "bun" && k > count * 0.8) wind(path, steps, random);
    if (style === "curls") curl(path, steps, random);
    if (full.wave) {
      swing(path, steps, lock?.phase ?? 0, full);
      const side = root.at[0] >= PARTING ? 1 : -1;
      for (let i = 1; i < steps; i++) {
        const [x, y, z] = path.subarray(i * 3, i * 3 + 3);
        path.set(clearOfFace([x, y, z], puff, side), i * 3);
      }
    }
    const tone = (lock?.tone ?? 0.95) * mix(0.5, 1.15, under);
    ribbons.set(k, path, wide, tone * (0.85 + random() * 0.3));
  }
  return ribbons.geometry();
}

const BROW_HAIRS = 520;

/** The three of `near` closest to a place on the face, nearer ones weighing more. */
function threeClosest(
  base: Float32Array,
  near: number[],
  x: number,
  y: number,
) {
  const best = [0, 1, 2].map(() => ({ i: 0, weight: 0 }));
  for (const i of near) {
    const d = (base[i * 3] - x) ** 2 + (base[i * 3 + 1] - y) ** 2;
    const weight = 1 / (d + 1e-8);
    const place = best.findIndex((other) => weight > other.weight);
    if (place < 0) continue;
    best.splice(place, 0, { i, weight });
    best.pop();
  }
  return best;
}

/** The face shapes that bend the eyebrows, in the order of the geometry's own.
 * Raising both (`brow`) moves the whole mesh. */
export const BROW_SHAPES = ["sad", "knit"] as const;
/** Hairs show a movement less than skin, so they go a little further. */
const BROW_GAIN = 1.25;

/** Eyebrows: short hairs on the skin above each eye. */
export function eyebrows(
  model: HeadModel,
  points: Float32Array,
  normals: Float32Array,
): THREE.BufferGeometry {
  const { base, part } = model;
  const random = chance(106);
  const near: number[] = [];
  for (let i = 0; i < part.length; i++) {
    const [x, y, z] = [base[i * 3], base[i * 3 + 1], base[i * 3 + 2]];
    const above = z > 0.075 && y > 0.305 && y < 0.345 && Math.abs(x) < 0.062;
    if (above && part[i] === PART.skin) near.push(i);
  }
  const ribbons = new Ribbons(BROW_HAIRS, 2);
  const path = new Float32Array(6);
  for (let k = 0; k < BROW_HAIRS; k++) {
    const side = k % 2 ? 1 : -1;
    const u = random(); // from the nose outwards
    const spread = (random() - 0.5) * mix(0.0062, 0.0018, u);
    const x = side * (0.0105 + u * 0.034);
    const arch = Math.sin(Math.min(1, u * 1.25) * 2) * 0.0058;
    const y = 0.3172 + arch - smooth(u, 0.6, 1) * 0.0052 + spread;
    const closest = threeClosest(base, near, x, y);
    const sum = closest.reduce((total, { weight }) => total + weight, 0);
    const long = 0.0062 + random() * 0.003;
    const way = [side * mix(0.45, 1, u), mix(0.75, -0.25, u), -0.75 * u];
    const off = [x, y];
    for (let c = 0; c < 3; c++) {
      let skin = 0;
      let out = 0;
      for (const { i, weight } of closest) {
        const beside = c < 2 ? off[c] - base[i * 3 + c] : 0;
        skin += ((points[i * 3 + c] + beside) * weight) / sum;
        out += (normals[i * 3 + c] * weight) / sum;
      }
      path[c] = skin + out * 0.0008;
      path[3 + c] = skin + out * 0.002 + way[c] * long;
    }
    ribbons.set(k, path, 0.00045, 1 + random() * 0.6);
  }
  const geometry = ribbons.geometry();
  geometry.morphTargetsRelative = true;
  geometry.morphAttributes.position = BROW_SHAPES.map((shape) =>
    withSkin(model, points, near, geometry, shape),
  );
  return geometry;
}

/** How each point of `geometry` moves with the skin nearest to it. */
function withSkin(
  { face, faceScale, shapes }: HeadModel,
  points: Float32Array,
  near: number[],
  geometry: THREE.BufferGeometry,
  shape: string,
): THREE.BufferAttribute {
  const at = geometry.getAttribute("position");
  const moved = new Float32Array(at.count * 3);
  const k = shapes.indexOf(shape);
  const scale = (faceScale[k] / 127) * BROW_GAIN;
  for (let v = 0; v < at.count; v++) {
    const closest = threeClosest(points, near, at.getX(v), at.getY(v));
    const sum = closest.reduce((total, { weight }) => total + weight, 0);
    for (const { i, weight } of closest) {
      const share = (scale * weight) / sum;
      for (let c = 0; c < 3; c++) {
        moved[v * 3 + c] += face[k * points.length + i * 3 + c] * share;
      }
    }
  }
  return new THREE.BufferAttribute(moved, 3);
}
