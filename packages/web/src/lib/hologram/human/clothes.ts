import * as THREE from "three";
import type { Top } from "../look";
import { mix, smooth } from "./model";

export interface Cloth {
  geometry: THREE.BufferGeometry;
  gain: number;
}

/** A point of a ring: `s` and `c` are its place left to right and back to front. */
type Ring = (s: number, c: number) => [x: number, y: number, z: number];

/** How far round the front of the neck a point is, 0 at the back. */
const toFront = (c: number) => smooth(c, -0.2, 1);
const power = (v: number, e: number) => Math.sign(v) * Math.abs(v) ** e;

function surface(points: number[], index: number[]): THREE.BufferGeometry {
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute(
    "position",
    new THREE.Float32BufferAttribute(points, 3),
  );
  geometry.setIndex(index);
  geometry.computeVertexNormals();
  return geometry;
}

/** The two triangles between four neighbours of a grid `row` points wide. */
const cell = (a: number, row: number) => [
  a,
  a + 1,
  a + row,
  a + 1,
  a + row + 1,
  a + row,
];

/** A skin stretched over rings, from the first to the last. */
function loft(rings: Ring[], around = 96): THREE.BufferGeometry {
  const row = around + 1;
  const points = rings.flatMap((ring) =>
    Array.from({ length: row }, (_, i) => {
      const angle = (i / around) * Math.PI * 2;
      return ring(Math.sin(angle), Math.cos(angle));
    }).flat(),
  );
  const index: number[] = [];
  for (let j = 0; j < rings.length - 1; j++) {
    for (let i = 0; i < around; i++) index.push(...cell(j * row + i, row));
  }
  const geometry = surface(points, index);
  // The first and last point of a ring are the same place: no seam in the light.
  const normal = geometry.getAttribute("normal");
  for (let j = 0; j < rings.length; j++) {
    const [a, b] = [j * row, j * row + around];
    const shared = new THREE.Vector3()
      .fromBufferAttribute(normal, a)
      .add(new THREE.Vector3().fromBufferAttribute(normal, b))
      .normalize();
    normal.setXYZ(a, shared.x, shared.y, shared.z);
    normal.setXYZ(b, shared.x, shared.y, shared.z);
  }
  return geometry;
}

/** From the hem to the neck: height, half width, half depth, middle depth and how
 * square the ring is. */
const BODY = [
  [-0.2, 0.2, 0.108, 0, 0.72],
  [-0.1, 0.205, 0.112, 0.002, 0.72],
  [-0.02, 0.212, 0.112, 0.002, 0.74],
  [0.035, 0.212, 0.106, 0, 0.78],
  [0.07, 0.2, 0.098, -0.004, 0.82],
  [0.094, 0.176, 0.09, -0.008, 0.86],
  [0.111, 0.142, 0.083, -0.01, 0.9],
  [0.125, 0.108, 0.077, -0.01, 0.95],
  [0.136, 0.084, 0.07, -0.008, 1],
  [0.143, 0.07, 0.064, -0.006, 1],
];

/** The body at `t`, 0 to 1, as a smooth curve through the rows above. */
function bodyAt(t: number): number[] {
  const at = t * (BODY.length - 1);
  const i = Math.min(BODY.length - 2, Math.floor(at));
  const u = at - i;
  const row = (k: number) => BODY[Math.max(0, Math.min(BODY.length - 1, k))];
  return BODY[0].map((_, c) => {
    const [a, b, d, e] = [i - 1, i, i + 1, i + 2].map((k) => row(k)[c]);
    return (
      0.5 *
      (2 * b +
        (d - a) * u +
        (2 * a - 5 * b + 4 * d - e) * u * u +
        (3 * b - a - 3 * d + e) * u * u * u)
    );
  });
}

function torso(shoulders: number, dip: number): THREE.BufferGeometry {
  const steps = 40;
  return loft(
    Array.from({ length: steps + 1 }, (_, j): Ring => {
      const [y, width, depth, middle, square] = bodyAt(j / steps);
      const neck = smooth(j / steps, 0.62, 1);
      return (s, c) => {
        const front = toFront(c); // the neckline is lower at the front
        return [
          power(s, square) * width * mix(shoulders, 1, neck),
          y - neck * front * dip + neck * (1 - front) * 0.012,
          power(c, square) * depth + middle + neck * front * dip * 0.28,
        ];
      };
    }),
  );
}

interface Band {
  y: number;
  width: number;
  depth: number;
  middle: number;
  /** How much lower it lies at the front. */
  front: number;
  thick: number;
  high: number;
}

/** A thick band around the neck. */
function band(b: Band): THREE.BufferGeometry {
  return loft(
    Array.from({ length: 13 }, (_, j): Ring => {
      const angle = (j / 12) * Math.PI * 2;
      const out = Math.cos(angle) * b.thick;
      return (s, c) => {
        const front = toFront(c);
        return [
          s * (b.width + out),
          b.y -
            front * b.front +
            (1 - front) * 0.012 +
            Math.sin(angle) * b.high,
          c * (b.depth + out) + b.middle + front * b.front * 0.28,
        ];
      };
    }),
  );
}

/** One side of an open collar; `side` is -1 or 1. */
function collarLeaf(side: number): THREE.BufferGeometry {
  const [long, wide] = [28, 6];
  const points: number[] = [];
  const index: number[] = [];
  for (let i = 0; i <= long; i++) {
    for (let j = 0; j <= wide; j++) {
      const [u, v] = [i / long, j / wide];
      const angle = Math.PI * (1 - u) * 0.985 + 0.045;
      const front = toFront(Math.cos(angle));
      const tip = smooth(u, 0.72, 1);
      const out = v * 0.011 + (v > 0 ? 0.003 : 0);
      points.push(
        side * (Math.sin(angle) * (0.0655 + out) + tip * v * 0.02 + 0.002),
        0.17 - front * 0.04 - v * (0.03 + tip * 0.026),
        Math.cos(angle) * (0.061 + out) -
          0.004 +
          front * 0.012 +
          tip * v * 0.008,
      );
      if (i < long && j < wide)
        index.push(...cell(i * (wide + 1) + j, wide + 1));
    }
  }
  return surface(points, index);
}

function button(i: number): THREE.BufferGeometry {
  return new THREE.SphereGeometry(0.0042, 12, 8)
    .scale(1, 1, 0.5)
    .translate(0, 0.068 - i * 0.042, 0.107 + Math.min(i, 2) * 0.0045);
}

/** The hood, lying on the back. */
function hood(): THREE.BufferGeometry {
  return loft(
    Array.from({ length: 15 }, (_, j): Ring => {
      const angle = (j / 14) * Math.PI;
      const [up, out] = [Math.cos(angle), Math.sin(angle)];
      return (s, c) => {
        const back = smooth(-c, -0.55, 0.9);
        return [
          s * (0.082 + back * 0.03 * out),
          0.13 + up * 0.028 * (0.5 + back) + back * 0.02,
          c * (0.074 + back * 0.045 * out) - 0.01,
        ];
      };
    }),
  );
}

function cord(side: number): THREE.BufferGeometry {
  const path = new THREE.CatmullRomCurve3(
    [
      [0.024, 0.116, 0.073],
      [0.027, 0.09, 0.098],
      [0.029, 0.04, 0.113],
      [0.028, 0, 0.119],
    ].map(([x, y, z]) => new THREE.Vector3(x * side, y, z)),
  );
  return new THREE.TubeGeometry(path, 24, 0.0024, 8);
}

const DIP: Record<Top, number> = {
  round: 0.028,
  roll: 0.012,
  shirt: 0.05,
  hoodie: 0.012,
};

export function details(top: Top): Cloth[] {
  const both = [-1, 1];
  switch (top) {
    case "round":
      return [
        {
          gain: 1,
          geometry: band({
            y: 0.143,
            width: 0.0705,
            depth: 0.0645,
            middle: -0.006,
            front: 0.028,
            thick: 0.0035,
            high: 0.0055,
          }),
        },
      ];
    case "roll":
      return [
        {
          gain: 0.85,
          geometry: band({
            y: 0.158,
            width: 0.064,
            depth: 0.06,
            middle: -0.003,
            front: 0.016,
            thick: 0.0055,
            high: 0.024,
          }),
        },
        {
          gain: 1,
          geometry: band({
            y: 0.176,
            width: 0.0625,
            depth: 0.0585,
            middle: 0,
            front: 0.018,
            thick: 0.0065,
            high: 0.011,
          }),
        },
      ];
    case "shirt":
      return [
        ...both.map((side) => ({ gain: 1, geometry: collarLeaf(side) })),
        ...[0, 1, 2, 3].map((i) => ({ gain: 1.5, geometry: button(i) })),
      ];
    case "hoodie":
      return [
        {
          gain: 0.9,
          geometry: band({
            y: 0.146,
            width: 0.077,
            depth: 0.069,
            middle: -0.008,
            front: 0.028,
            thick: 0.009,
            high: 0.012,
          }),
        },
        { gain: 0.7, geometry: hood() },
        ...both.map((side) => ({ gain: 1.1, geometry: cord(side) })),
      ];
  }
}

/** Shoulders in a top. */
export function clothes(top: Top, shoulders: number): Cloth[] {
  return [
    { gain: 0.62, geometry: torso(shoulders * 0.9, DIP[top]) },
    ...details(top),
  ];
}
