import * as THREE from "three";
import { chance, type HologramLook } from "../look";
import { addGlow, type HologramUniforms } from "../material";
import { type Mouth, SHUT } from "../mouth";
import type { Figure, FigureFrame } from "../shapes";
import { clothes } from "./clothes";
import { eyebrows, hair } from "./hair";
import {
  type HeadModel,
  headPoints,
  loadModel,
  PART,
  scalp,
  smooth,
} from "./model";

/** How bright each part is: skin, mouth, gums, teeth, tongue, eye, iris, pupil, lips. */
const SHADES = [1, 0.22, 0.3, 0.8, 0.34, 1.3, 0.5, 0.05, 0.6];
/** The head turns here, at the top of the neck; the shoulders stay. */
const PIVOT = 0.15;
const BLINK_S = 0.17;

function shades(model: HeadModel, look: HologramLook): Float32Array {
  const { base, part } = model;
  // Under hair the skin is darker, so the hair stands out.
  const covered = look.hair === "bald" ? 0 : look.hair === "buzz" ? 0.5 : 0.8;
  return Float32Array.from(part, (p, i) => {
    const [x, y, z] = [base[i * 3], base[i * 3 + 1], base[i * 3 + 2]];
    if (p === PART.skin) return 1 - scalp(x, y, z) * covered;
    const inside = p === PART.gums || p === PART.teeth || p === PART.tongue;
    return SHADES[p] * (inside ? smooth(z, 0.085, 0.122) : 1);
  });
}

function headGeometry(model: HeadModel, look: HologramLook) {
  const points = headPoints(model, look.face);
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(points, 3));
  geometry.setIndex(new THREE.BufferAttribute(model.index, 1));
  geometry.computeVertexNormals();
  geometry.setIndex(new THREE.BufferAttribute(model.shown, 1));
  geometry.setAttribute(
    "shade",
    new THREE.BufferAttribute(shades(model, look), 1),
  );
  const n = points.length;
  geometry.morphTargetsRelative = true;
  geometry.morphAttributes.position = model.shapes.map((_, k) => {
    const scale = model.faceScale[k] / 127;
    const moved = model.face.subarray(k * n, (k + 1) * n);
    return new THREE.BufferAttribute(
      Float32Array.from(moved, (v) => v * scale),
      3,
    );
  });
  const normals = geometry.getAttribute("normal").array as Float32Array;
  return { geometry, points, normals };
}

/** What the face wants to do now, by face shape. */
export function expression(
  { state, level, time }: FigureFrame,
  mouth: Mouth,
  blink: number,
): Record<string, number> {
  const speaking = state === "speaking";
  // Between two sounds of a sentence the lips meet.
  const shut = speaking && level > 0.05 ? Math.max(0, 1 - mouth.open * 6) : 0;
  return {
    jaw: mouth.open * 0.85,
    wide: Math.max(0, mouth.wide) * 0.6,
    round: Math.max(0, -mouth.wide) * 0.9,
    press: shut * 0.7,
    smile: speaking ? 0.2 : 0.45,
    blinkL: blink,
    blinkR: blink,
    brow:
      state === "thinking"
        ? 0.8
        : level * 0.35 + Math.max(0, Math.sin(time * 0.7)) * 0.1,
  };
}

const speedOf = (shape: string) =>
  shape.startsWith("blink")
    ? 60
    : shape === "smile" || shape === "brow"
      ? 6
      : 32;

/** Blinks at uneven moments, like people do. */
function blinker(): (time: number) => number {
  const random = chance(14);
  let next = 1.2;
  return (time) => {
    if (time > next + BLINK_S) next = time + 1.8 + random() * 3.6;
    return time > next ? Math.sin(((time - next) / BLINK_S) * Math.PI) : 0;
  };
}

/** The download goes on for the other figures; this one stops waiting for it. */
async function untilAborted<T>(work: Promise<T>, signal: AbortSignal) {
  signal.throwIfAborted();
  let stop = () => {};
  const aborted = new Promise<never>((_, reject) => {
    stop = () => reject(signal.reason);
    signal.addEventListener("abort", stop);
  });
  try {
    return await Promise.race([work, aborted]);
  } finally {
    signal.removeEventListener("abort", stop);
  }
}

/** A person: head and shoulders, with a face that speaks, blinks and smiles. */
export async function createHuman(
  look: HologramLook,
  shared: HologramUniforms,
  signal: AbortSignal,
  detail = 1,
): Promise<Figure> {
  const model = await untilAborted(loadModel(), signal);
  const { geometry, points, normals } = headGeometry(model, look);
  const head = new THREE.Group();
  const faces = addGlow(head, geometry, shared, { shaded: true });
  for (const mesh of faces) mesh.updateMorphTargets();
  const threads = hair(model, points, normals, look.hair, detail);
  if (threads) addGlow(head, threads, shared, { ribbon: true });
  const brows = addGlow(head, eyebrows(model, points, normals), shared, {
    gain: 0.95,
    ribbon: true,
  });
  for (const child of head.children) child.position.y = -PIVOT;
  head.position.y = PIVOT;

  const object = new THREE.Group();
  object.add(head);
  for (const { geometry: cloth, gain } of clothes(look.top, look.shoulders)) {
    addGlow(object, cloth, shared, { gain });
  }
  object.scale.setScalar(2.7);
  object.position.y = -0.6;

  const blink = blinker();
  const shown = new Map<string, number>();
  return {
    object,
    tick(frame) {
      const { time, delta, level, state } = frame;
      // Without a sound to follow, as in a text chat, loudness moves the mouth.
      const mouth =
        frame.mouth ??
        (level > 0
          ? { open: level, wide: Math.sin(time * 5) * 0.4 * level }
          : SHUT);
      const wanted = expression(frame, mouth, blink(time));
      model.shapes.forEach((shape, i) => {
        const from = shown.get(shape) ?? 0;
        const step = Math.min(1, delta * speedOf(shape));
        const value = from + ((wanted[shape] ?? 0) - from) * step;
        shown.set(shape, value);
        for (const mesh of faces) {
          if (mesh.morphTargetInfluences) mesh.morphTargetInfluences[i] = value;
        }
      });
      for (const mesh of brows) {
        mesh.position.y = (shown.get("brow") ?? 0) * 0.0055 - PIVOT;
      }
      head.rotation.set(
        Math.sin(time * 0.8) * 0.018 + level * 0.035,
        Math.sin(time * 0.43) * 0.05,
        (state === "thinking" ? 0.06 : 0) + Math.sin(time * 0.5) * 0.02,
      );
    },
  };
}
