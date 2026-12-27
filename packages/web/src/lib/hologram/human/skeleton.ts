import * as THREE from "three";
import { type PackedArray, readPacked, sharedFile } from "./packed";
import type { Arm, Leg } from "./pose";

export interface BodyModel {
  /** From the head's own numbers to the body's. */
  shift: THREE.Vector3;
  joints: { name: string; parent: number; at: number[] }[];
  parts: Record<string, THREE.BufferGeometry>;
}

type PackedPart = Record<"base" | "index" | "joint" | "weight", PackedArray> & {
  sleeve?: PackedArray;
};
interface Header {
  shift: number[];
  joints: BodyModel["joints"];
  parts: Record<string, PackedPart>;
}

export function readBody(file: ArrayBuffer): BodyModel {
  const { header, get } = readPacked<Header>(file);
  const parts = Object.entries(header.parts).map(([name, part]) => {
    const geometry = new THREE.BufferGeometry();
    const points = Float32Array.from(get(part.base), (v) => (v / 32767) * 2);
    geometry.setAttribute("position", new THREE.BufferAttribute(points, 3));
    geometry.setIndex(new THREE.BufferAttribute(get(part.index), 1));
    geometry.setAttribute(
      "skinIndex",
      new THREE.BufferAttribute(get(part.joint), 4),
    );
    geometry.setAttribute(
      "skinWeight",
      new THREE.BufferAttribute(get(part.weight), 4, true),
    );
    if (part.sleeve) {
      geometry.setAttribute(
        "sleeve",
        new THREE.BufferAttribute(get(part.sleeve), 1, true),
      );
    }
    geometry.computeVertexNormals();
    return [name, geometry];
  });
  const shift = new THREE.Vector3().fromArray(header.shift);
  return { shift, joints: header.joints, parts: Object.fromEntries(parts) };
}

/** Shorter than the wait for a small picture, so a body that does not come leaves
 * time to draw the head instead. */
const BODY_MS = 12_000;
export const loadBody = sharedFile("/holograms/body-2.bin", readBody, {
  timeout: BODY_MS,
  rest: 60_000,
});

const X = new THREE.Vector3(1, 0, 0);
const Z = new THREE.Vector3(0, 0, 1);
const turn = (axis: THREE.Vector3, angle: number) =>
  new THREE.Quaternion().setFromAxisAngle(axis, angle);

export type Side = "right" | "left";
/** How far each part of a finger bends in a fist. */
const BEND = [1.1, 1.5, 1];

/** The bones, with the few turns a pose is made of. */
export class Bones {
  readonly bone: Record<string, THREE.Bone> = {};
  /** Where each joint is before anything turns. */
  readonly at: Record<string, THREE.Vector3> = {};
  readonly root: THREE.Bone;
  readonly skeleton: THREE.Skeleton;

  constructor({ joints }: BodyModel) {
    const bones = joints.map(({ name, parent, at }) => {
      const bone = new THREE.Bone();
      const place = new THREE.Vector3().fromArray(at);
      this.bone[name] = bone;
      this.at[name] = place;
      bone.position.copy(place);
      if (parent >= 0) {
        const { name: above } = joints[parent];
        bone.position.sub(this.at[above]);
        this.bone[above].add(bone);
      }
      return bone;
    });
    this.root = bones[0];
    this.root.updateMatrixWorld(true);
    this.skeleton = new THREE.Skeleton(bones);
  }

  private way(from: string, to: string): THREE.Vector3 {
    return this.at[to].clone().sub(this.at[from]).normalize();
  }

  arm(side: Side, pose: Arm): void {
    const sign = side === "right" ? 1 : -1;
    const upper = this.way(`${side}_arm`, `${side}_elbow`);
    const lower = this.way(`${side}_elbow`, `${side}_hand`);
    // The model holds its arms out; this much brings them down.
    const down = Math.PI / 2 - Math.atan2(-upper.y, Math.abs(upper.x));
    const hinge = new THREE.Vector3().crossVectors(lower, Z).normalize();
    this.bone[`${side}_arm`].quaternion
      .copy(turn(X, -pose.forward))
      .multiply(turn(Z, sign * (down - pose.out)))
      .multiply(turn(upper, -sign * pose.turn));
    this.bone[`${side}_elbow`].quaternion.copy(turn(hinge, pose.elbow));
    this.bone[`${side}_hand`].quaternion.copy(turn(hinge, pose.wave));
    for (const finger of ["index", "middle", "ring", "pinky"]) {
      BEND.forEach((bend, i) => {
        this.bone[`${side}_hand_${finger}_${i + 1}`].quaternion.copy(
          turn(Z, sign * pose.fist * bend),
        );
      });
    }
    for (const part of [2, 3]) {
      this.bone[`${side}_hand_thumb_${part}`].quaternion.copy(
        turn(Z, sign * pose.fist * 0.5),
      );
    }
  }

  leg(side: Side, { forward, knee }: Leg, roll: number): void {
    this.bone[`${side}_leg`].quaternion
      .copy(turn(Z, roll))
      .multiply(turn(X, -forward));
    this.bone[`${side}_knee`].quaternion.copy(turn(X, knee));
    // The foot stays flat until the heel lifts.
    this.bone[`${side}_foot`].quaternion
      .copy(turn(Z, -roll))
      .multiply(turn(X, (forward - knee) * 0.75));
  }
}
