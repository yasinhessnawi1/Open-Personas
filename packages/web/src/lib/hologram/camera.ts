import * as THREE from "three";
import type { Shot } from "./human/director";

/** The camera's angle of view, in degrees. */
export const FIELD = 27;

export interface View {
  from: THREE.Vector3;
  look: THREE.Vector3;
}

const NEAR = {
  // Down to the hips.
  half: { down: 0.27, distance: 2.25 },
  close: { down: 0.03, distance: 1.25 },
  // In a small round picture: down to the elbows.
  avatar: { down: 0.15, distance: 1.75 },
} as const;
const FAR = { height: 0.02, distance: 4.4 };
/** On a stage narrower than this the camera steps back, so nobody who walks to
 * the side is cut off. */
const NARROW = 0.75;

/** Beside a chat: how much of the stage is in the picture from side to side, so
 * the shoulders fill it, and the nearest the camera comes. */
const BESIDE = { wide: 0.45, nearest: 1.7 };
const SLOPE = 2 * Math.tan(THREE.MathUtils.degToRad(FIELD / 2));

/** Where the camera wants to be. Near by it follows the face; from afar it keeps
 * the floor in view, and the person walks through the picture. */
export function viewOf(
  shot: Shot | "avatar",
  face: THREE.Vector3,
  aspect: number,
): View {
  const back = Math.max(1, NARROW / aspect);
  if (shot === "whole") {
    const look = new THREE.Vector3(0, FAR.height, 0);
    const from = look
      .clone()
      .add(new THREE.Vector3(0, 0.14, FAR.distance * back));
    return { look, from };
  }
  if (shot === "beside") {
    const distance = Math.max(BESIDE.nearest, BESIDE.wide / (SLOPE * aspect));
    // The face stands in the upper part, the body fills the rest.
    const down = distance * SLOPE * 0.2;
    const look = face.clone().sub(new THREE.Vector3(0, down, 0));
    const from = look.clone().add(new THREE.Vector3(0, down * 0.5, distance));
    return { look, from };
  }
  const { down, distance } = NEAR[shot];
  const look = face.clone().sub(new THREE.Vector3(0, down, 0));
  const from = look.clone().add(new THREE.Vector3(0, 0.02, distance * back));
  return { look, from };
}
