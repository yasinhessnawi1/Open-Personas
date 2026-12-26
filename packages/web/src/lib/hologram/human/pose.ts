/** How a body stands: angles in radians, 0 is hanging or straight. */
export interface Arm {
  /** Away from the body. */
  out: number;
  /** Forward. */
  forward: number;
  /** Turned about its own length; more brings the hand to the middle. */
  turn: number;
  elbow: number;
  /** 0 an open hand, 1 a fist. */
  fist: number;
  /** The hand from side to side. */
  wave: number;
}
export interface Leg {
  forward: number;
  knee: number;
}
export interface Pose {
  right: Arm;
  left: Arm;
  rightLeg: Leg;
  leftLeg: Leg;
  /** The upper body: forward, turned, to the side. */
  lean: number;
  twist: number;
  tilt: number;
  /** The weight over the right (-1) or the left (1) foot. */
  weight: number;
}

const HANG: Arm = {
  out: 0.12,
  forward: 0.03,
  turn: 0,
  elbow: 0.2,
  fist: 0.28,
  wave: 0,
};
const arm = (a: Partial<Arm> = {}): Arm => ({ ...HANG, ...a });
const STAND: Leg = { forward: 0, knee: 0.03 };
export const REST: Pose = {
  right: HANG,
  left: HANG,
  rightLeg: STAND,
  leftLeg: STAND,
  lean: 0,
  twist: 0,
  tilt: 0,
  weight: 0,
};

export type Gesture =
  | "none"
  | "wave"
  | "think"
  | "open"
  | "heart"
  | "explain"
  | "cheer";

/** The arms and the upper body of a gesture, `t` seconds in. */
export function gesture(name: Gesture, t: number): Partial<Pose> {
  switch (name) {
    case "wave":
      return {
        right: arm({
          out: 0.75,
          forward: 0.35,
          turn: -1.25,
          elbow: 2.05,
          fist: 0.05,
          wave: Math.sin(t * 9) * 0.38,
        }),
        tilt: -0.03,
      };
    case "think":
      return {
        right: arm({
          out: 0.12,
          forward: 0.62,
          turn: 0.62,
          elbow: 2.28,
          fist: 0.62,
        }),
        left: arm({
          out: 0.1,
          forward: 0.3,
          turn: 1.12,
          elbow: 1.5,
          fist: 0.35,
        }),
        lean: 0.05,
        tilt: 0.03,
      };
    case "open":
      return {
        right: arm({
          out: 0.5,
          forward: 0.42,
          turn: -0.5,
          elbow: 1.05,
          fist: 0.08,
        }),
        left: arm({
          out: 0.5,
          forward: 0.42,
          turn: -0.5,
          elbow: 1.05,
          fist: 0.08,
        }),
      };
    case "heart":
      return {
        right: arm({
          out: 0.14,
          forward: 0.4,
          turn: 1.0,
          elbow: 2.0,
          fist: 0.12,
        }),
        lean: 0.06,
      };
    case "explain":
      return {
        right: arm({
          out: 0.22,
          forward: 0.38 + Math.sin(t * 2.3) * 0.12,
          turn: 0.15,
          elbow: 1.35 + Math.sin(t * 3.1) * 0.22,
          fist: 0.15,
        }),
        left: arm({
          out: 0.2,
          forward: 0.3 + Math.sin(t * 1.9 + 2) * 0.12,
          turn: 0.2,
          elbow: 1.2 + Math.sin(t * 2.7 + 1) * 0.22,
          fist: 0.2,
        }),
      };
    case "cheer":
      return {
        right: arm({
          out: 2.3,
          forward: 0.25,
          elbow: 0.5 + Math.sin(t * 8) * 0.15,
          fist: 0.85,
        }),
        left: arm({
          out: 2.3,
          forward: 0.25,
          elbow: 0.5 + Math.sin(t * 8) * 0.15,
          fist: 0.85,
        }),
        lean: -0.06,
      };
    default:
      return {};
  }
}

/** Moves every number a share of the way. */
function between<T extends object>(from: T, to: T, share: number): T {
  const goal = to as Record<string, number>;
  const moved = Object.entries(from).map(([key, value]) => [
    key,
    value + (goal[key] - value) * share,
  ]);
  return Object.fromEntries(moved) as T;
}

/** Moves a pose a share of the way to another. */
export function toward(from: Pose, to: Pose, share: number): Pose {
  const { right, left, rightLeg, leftLeg, ...upper } = from;
  const { right: r, left: l, rightLeg: rl, leftLeg: ll, ...goal } = to;
  return {
    ...between(upper, goal, share),
    right: between(right, r, share),
    left: between(left, l, share),
    rightLeg: between(rightLeg, rl, share),
    leftLeg: between(leftLeg, ll, share),
  };
}

/** Metres walked for one full turn of `phase` (two steps). */
export const STRIDE = 1.22;

/** The legs and arms of a walk. `share` is 0 standing to 1 walking. */
export function walk(
  phase: number,
  share: number,
): Pick<Pose, "rightLeg" | "leftLeg" | "lean" | "twist"> & { swing: number } {
  const leg = (at: number): Leg => ({
    forward: (Math.sin(at) * 0.4 + 0.04) * share,
    knee: 0.03 + (0.1 + 0.6 * Math.max(0, Math.cos(at + 0.3)) ** 1.6) * share,
  });
  return {
    rightLeg: leg(phase),
    leftLeg: leg(phase + Math.PI),
    lean: 0.05 * share,
    twist: Math.sin(phase) * 0.09 * share,
    swing: Math.sin(phase) * 0.36 * share,
  };
}
