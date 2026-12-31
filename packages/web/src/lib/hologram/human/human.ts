import * as THREE from "three";
import { chance, type HologramLook } from "../look";
import { addGlow, type HologramUniforms } from "../material";
import { type Mouth, SHUT } from "../mouth";
import type { FigureFrame } from "../shapes";
import { CALM, type Mood } from "./feelings";
import { BROW_POINT, createGaze, eyeTurns, type Look, turnsOf } from "./gaze";
import { BROW_SHAPES, eyebrows, hair } from "./hair";
import {
  type HeadModel,
  headPoints,
  loadModel,
  PART,
  scalp,
  smooth,
} from "./model";
import { untilAborted } from "./packed";

/** How bright each part is: skin, mouth, gums, teeth, tongue, eye, iris, pupil, lips. */
const SHADES = [1, 0.22, 0.3, 0.8, 0.34, 1.3, 0.5, 0.05, 0.6];
/** The head turns here, at the top of the neck; the shoulders stay. */
export const PIVOT = 0.15;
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
  geometry.morphAttributes.position.push(...eyeTurns(model, points));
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

/** Shapes that speech needs too. */
const LIPS = new Set(["smile", "frown", "press", "wide", "round"]);

/** Puts a feeling on the face. Speech keeps the lips: a feeling has what it leaves. */
export function withMood(
  face: Record<string, number>,
  mood: Mood,
  mouth: Mouth,
): Record<string, number> {
  const own = 1 - mood.strength;
  const left = 1 - Math.min(0.55, mouth.open);
  const shown: Record<string, number> = {
    ...face,
    smile: face.smile * own,
    brow: face.brow * (0.35 + own * 0.65),
  };
  for (const [shape, value] of mood.face) {
    if (shape === "lids") {
      shown.blinkL = Math.max(shown.blinkL, value);
      shown.blinkR = Math.max(shown.blinkR, value);
    } else {
      const share = LIPS.has(shape) ? left : 1;
      shown[shape] = (shown[shape] ?? 0) + value * share;
    }
  }
  return shown;
}

/** The upper lids go with the eyes. */
function withLids(
  face: Record<string, number>,
  { pitch }: Look,
): Record<string, number> {
  const lid = Math.max(0, -pitch) * 1.1;
  return {
    ...face,
    blinkL: Math.min(1, face.blinkL + lid),
    blinkR: Math.min(1, face.blinkR + lid),
    wideEyes: (face.wideEyes ?? 0) + Math.max(0, pitch) * 1.2,
  };
}

/** The share of the way a face shape goes in a second. */
const SPEEDS: Record<string, number> = {
  blinkL: 60,
  blinkR: 60,
  smile: 6,
  brow: 6,
  sad: 14,
  knit: 14,
  squint: 14,
  frown: 14,
  wideEyes: 14,
};
const speedOf = (shape: string) => SPEEDS[shape] ?? 32;

/** Blinks at uneven moments, like people do. */
function blinker(): (time: number) => number {
  const random = chance(14);
  let next = 1.2;
  return (time) => {
    if (time > next + BLINK_S) next = time + 1.8 + random() * 3.6;
    return time > next ? Math.sin(((time - next) / BLINK_S) * Math.PI) : 0;
  };
}

/** The most the head turns to somebody, and the share of the way it goes; the
 * eyes do the rest. */
const HEAD_REACH = 0.7;
const HEAD_SHARE = 0.6;
/** Somebody further round than this is behind them. */
const BEHIND = 1.5;

const seen = new THREE.Vector3();
/** Where `viewer` is, as `object` sees it from its own point `from`. */
function lookAt(
  viewer: THREE.Vector3,
  object: THREE.Object3D,
  from: THREE.Vector3,
): Look {
  const { x, y, z } = object.worldToLocal(seen.copy(viewer)).sub(from);
  return { yaw: Math.atan2(x, z), pitch: Math.atan2(y, Math.hypot(x, z)) };
}

/** Turns the head part of the way to the other person, and into a thought. */
function headTurner() {
  const at: Look = { yaw: 0, pitch: 0 };
  return (delta: number, viewer: Look, eyes: Look, thinking: boolean): Look => {
    const ahead = Math.abs(viewer.yaw) < BEHIND ? viewer.yaw * HEAD_SHARE : 0;
    const yaw = Math.min(HEAD_REACH, Math.max(-HEAD_REACH, ahead));
    const share = Math.min(1, delta * 4);
    at.yaw += (yaw + (thinking ? eyes.yaw * 0.25 : 0) - at.yaw) * share;
    at.pitch += ((thinking ? eyes.pitch * 0.4 : 0) - at.pitch) * share;
    return at;
  };
}

export interface Head {
  /** Turns about the top of the neck. */
  object: THREE.Group;
  tick(frame: FigureFrame): void;
}

/** Sets how much of one shape the meshes show. */
function setShape(meshes: THREE.Mesh[], i: number, value: number): void {
  for (const { morphTargetInfluences } of meshes) {
    if (morphTargetInfluences) morphTargetInfluences[i] = value;
  }
}

/** A head with hair, whose face speaks, blinks, smiles and looks at you. */
export async function createHead(
  look: HologramLook,
  shared: HologramUniforms,
  signal: AbortSignal,
  detail = 1,
): Promise<Head> {
  const model = await untilAborted(loadModel(), signal);
  const { geometry, points, normals } = headGeometry(model, look);
  const head = new THREE.Group();
  const faces = addGlow(head, geometry, shared, {
    shaded: true,
    tone: "skin",
    gain: 1.2,
  });
  for (const mesh of faces) mesh.updateMorphTargets();
  const threads = hair(model, points, normals, look.hair, detail);
  if (threads)
    addGlow(head, threads, shared, { ribbon: true, tone: "hair", gain: 1.35 });
  const brows = addGlow(head, eyebrows(model, points, normals), shared, {
    tone: "hair",
    gain: 0.95,
    ribbon: true,
  });
  for (const child of head.children) child.position.y = -PIVOT;

  for (const mesh of brows) mesh.updateMorphTargets();
  const between = BROW_POINT.clone().setY(BROW_POINT.y - PIVOT);

  const blink = blinker();
  const gaze = createGaze();
  const turnHead = headTurner();
  const shown = new Map<string, number>();
  return {
    object: head,
    tick(frame) {
      const { time, delta, level, state, mood, viewer } = frame;
      const thinking = state === "thinking";
      const bearing = mood?.bearing ?? CALM;
      const clock = mood?.clock ?? time;
      // Without a sound to follow, as in a text chat, loudness moves the mouth.
      const mouth =
        frame.mouth ??
        (level > 0
          ? { open: level, wide: Math.sin(time * 5) * 0.4 * level }
          : SHUT);
      let wanted = expression(frame, mouth, blink(clock));
      if (mood) wanted = withMood(wanted, mood, mouth);
      let turned: Look = { yaw: 0, pitch: 0 };
      if (viewer && head.parent) {
        const { away, down } = bearing;
        const eyes = gaze({
          time,
          delta,
          state,
          viewer: lookAt(viewer, head, between),
          away,
          down,
        });
        wanted = withLids(wanted, eyes);
        turnsOf(eyes).forEach((share, i) => {
          setShape(faces, model.shapes.length + i, share);
        });
        const from = lookAt(viewer, head.parent, head.position);
        turned = turnHead(delta, from, eyes, thinking);
      }
      model.shapes.forEach((shape, i) => {
        const from = shown.get(shape) ?? 0;
        const step = Math.min(1, delta * speedOf(shape));
        const value = from + ((wanted[shape] ?? 0) - from) * step;
        shown.set(shape, value);
        setShape(faces, i, value);
      });
      for (const mesh of brows) {
        mesh.position.y = (shown.get("brow") ?? 0) * 0.0055 - PIVOT;
      }
      BROW_SHAPES.forEach((shape, i) => {
        setShape(brows, i, shown.get(shape) ?? 0);
      });
      head.rotation.set(
        Math.sin(clock * 0.8) * 0.018 +
          level * 0.035 +
          bearing.nod -
          turned.pitch,
        Math.sin(clock * 0.43) * 0.05 + turned.yaw,
        (thinking ? 0.06 : 0) + Math.sin(clock * 0.5) * 0.02 + bearing.side,
      );
    },
  };
}
