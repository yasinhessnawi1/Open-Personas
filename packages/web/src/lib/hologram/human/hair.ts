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
}

const STYLES: Record<Exclude<HairStyle, "bald">, Style> = {
  buzz: { count: 5200, length: 0.006, steps: 3, lift: 0.9, wide: 0.0007 },
  short: { count: 5200, length: 0.03, steps: 7, lift: 0.7, wide: 0.0011 },
  swept: { count: 4800, length: 0.066, steps: 10, lift: 0.75, wide: 0.0012 },
  bob: { count: 4200, length: 0.2, steps: 16, lift: 0.32, wide: 0.0014 },
  long: { count: 4800, length: 0.29, steps: 22, lift: 0.3, wide: 0.0014 },
  curls: { count: 3600, length: 0.075, steps: 22, lift: 0.85, wide: 0.0012 },
  bun: { count: 4200, length: 0.17, steps: 15, lift: 0.12, wide: 0.0011 },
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
        toward: [-0.32, 0.1, -1],
        fall: 0.25,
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
        toward: [side * 0.9, -0.35, mix(-0.3, -0.2, front)],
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
  const { length, steps, lift, ...full } = STYLES[style];
  // Fewer threads are wider, so they still cover the head.
  const count = Math.round(full.count * detail);
  const wide = full.wide / detail ** 0.7;
  const random = chance(7);
  const pickRoot = rootPicker(model, points, normals, random);
  const reach = headReach(points, model.part);
  const ribbons = new Ribbons(count, steps);
  const path = new Float32Array(steps * 3);
  const loose = style === "long" || style === "bob" ? 0.011 : 0.008;

  for (let k = 0; k < count; k++) {
    const root = pickRoot();
    const grow = growth(style, root, length * (0.78 + random() * 0.3));
    const side = root.at[0] >= PARTING ? 1 : -1;
    const stray = [random(), random()].map(
      (r) => (r - 0.5) * (grow.parts ? 0.105 : 0.35),
    );
    const puff = 0.002 + random() * (style === "bun" ? 0.004 : loose);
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
        const sideways = grow.parts ? 1 - smooth(t, 0.12, 0.42) : 1;
        const [x, y, z] = grow.toward;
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
      if (r < need) {
        place = place.map(
          (v, c) => CENTRE[c] + ((v - CENTRE[c]) * need) / r,
        ) as Point;
      }
    }
    if (style === "bun" && k > count * 0.8) wind(path, steps, random);
    if (style === "curls") curl(path, steps, random);
    ribbons.set(k, path, wide, 0.55 + random() * 0.6);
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

/** Eyebrows: short hairs on the skin above each eye. */
export function eyebrows(
  { base, part }: HeadModel,
  points: Float32Array,
  normals: Float32Array,
): THREE.BufferGeometry {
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
  return ribbons.geometry();
}
