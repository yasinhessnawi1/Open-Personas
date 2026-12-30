/** Spec HG0, section 15: where a person looks, and the eyes that turn there. */
import * as THREE from "three";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { chance } from "../look";
import { type HeadModel, PART } from "./model";

/** A direction in radians: to their left (+) or right, and up (+) or down. */
export interface Look {
  yaw: number;
  pitch: number;
}

/** The furthest the eyes turn; the head has to do the rest. */
export const REACH: Readonly<Look> = { yaw: 0.44, pitch: 0.3 };
/** The middle of the left eyeball of the average head. */
const EYE = [0.03085, 0.3031, 0.0989] as const;
/** Between the eyes, where a look starts. */
export const BROW_POINT = new THREE.Vector3(0, EYE[1], EYE[2]);

/** The face shapes that turn both eyes as far as they go, in this order. */
const TURNS: readonly Look[] = [
  { yaw: REACH.yaw, pitch: 0 },
  { yaw: -REACH.yaw, pitch: 0 },
  { yaw: 0, pitch: REACH.pitch },
  { yaw: 0, pitch: -REACH.pitch },
];

/** How much of each of {@link TURNS} makes this look. */
export function turnsOf({ yaw, pitch }: Look): number[] {
  return [
    yaw / REACH.yaw,
    -yaw / REACH.yaw,
    pitch / REACH.pitch,
    -pitch / REACH.pitch,
  ].map((share) => Math.max(0, share));
}

/** The points of one eye, and the middle it turns about on this head. */
function eyeball(
  { base, part }: HeadModel,
  points: Float32Array,
  side: number,
) {
  const own: number[] = [];
  part.forEach((p, i) => {
    if (p >= PART.eye && p <= PART.pupil && base[i * 3] * side > 0) own.push(i);
  });
  const middle = [side * EYE[0], EYE[1], EYE[2]].map((average, c) => {
    const moved = own.reduce(
      (sum, i) => sum + points[i * 3 + c] - base[i * 3 + c],
      0,
    );
    return average + moved / own.length;
  });
  return { own, middle: new THREE.Vector3().fromArray(middle) };
}

/** Both eyes turned each way, as shapes for the geometry of the head. */
export function eyeTurns(
  model: HeadModel,
  points: Float32Array,
): THREE.BufferAttribute[] {
  const eyes = [1, -1].map((side) => eyeball(model, points, side));
  return TURNS.map(({ yaw, pitch }) => {
    const moved = new Float32Array(points.length);
    const turn = new THREE.Quaternion().setFromEuler(
      new THREE.Euler(-pitch, yaw, 0),
    );
    const from = new THREE.Vector3();
    const to = new THREE.Vector3();
    for (const { own, middle } of eyes) {
      for (const i of own) {
        from.fromArray(points, i * 3).sub(middle);
        to.copy(from)
          .applyQuaternion(turn)
          .sub(from)
          .toArray(moved, i * 3);
      }
    }
    return new THREE.BufferAttribute(moved, 3);
  });
}

const within = (value: number, most: number) =>
  Math.min(most, Math.max(-most, value));

export interface Glance {
  time: number;
  delta: number;
  state: AgentVisualState;
  /** Where the other person is, from between the eyes. */
  viewer: Look;
  /** How often the eyes leave them; 1 is usual. */
  away: number;
  /** How far the eyes are cast down. */
  down: number;
}

/**
 * Eyes jump from point to point and rest there. They stay with the other person
 * while listening, leave them while thinking, and come back when speech starts.
 */
export function createGaze(seed = 77): (glance: Glance) => Look {
  const random = chance(seed);
  const between = (from: number, to: number) => from + random() * (to - from);
  const at: Look = { yaw: 0, pitch: 0 };
  let offset: Look = { yaw: 0, pitch: 0 };
  let next = 0;
  let isAway = false;
  let was: AgentVisualState | null = null;

  const leaves = (state: AgentVisualState, often: number) => {
    if (state === "thinking") return random() < 0.85;
    // Never twice in a row, or it looks like not listening.
    const chanceOf = 0.16 * often * (state === "speaking" ? 1.5 : 1);
    return !isAway && random() < chanceOf;
  };
  const jump = (thinking: boolean): number => {
    if (!isAway) {
      // From eye to eye to mouth.
      offset = { yaw: between(-0.025, 0.025), pitch: between(-0.027, 0.018) };
      return between(0.5, 2);
    }
    const side = random() < 0.5 ? -1 : 1;
    offset = {
      yaw: side * between(0.2, 0.38),
      pitch: thinking ? between(0.1, 0.22) : between(-0.17, -0.05),
    };
    return thinking ? between(1, 2.6) : between(0.5, 1.3);
  };

  return ({ time, delta, state, viewer, away, down }) => {
    const changed = state !== was;
    if (changed || time >= next) {
      const thinking = state === "thinking";
      isAway = changed ? thinking : leaves(state, away);
      was = state;
      next = time + jump(thinking);
    }
    const share = Math.min(1, delta * 45);
    const yaw = within(viewer.yaw + offset.yaw, REACH.yaw);
    const pitch = within(viewer.pitch + offset.pitch - down, REACH.pitch);
    at.yaw += (yaw - at.yaw) * share;
    at.pitch += (pitch - at.pitch) * share;
    return at;
  };
}
