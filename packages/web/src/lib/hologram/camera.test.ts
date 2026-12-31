import * as THREE from "three";
import { expect, it } from "vitest";
import { FIELD, viewOf } from "./camera";

/** Metres to each side that are in the picture where the person walks. */
function reach(aspect: number) {
  const { from } = viewOf("whole", new THREE.Vector3(), aspect);
  return from.z * Math.tan(THREE.MathUtils.degToRad(FIELD / 2)) * aspect;
}

it("keeps a person who walks to the side in the picture on a narrow stage", () => {
  // 0.5 m aside, and an arm.
  for (const aspect of [0.4, 0.62, 0.8, 1.2]) {
    expect(reach(aspect)).toBeGreaterThan(0.76);
  }
});

it("follows the face from near by", () => {
  const face = new THREE.Vector3(0.3, 0.6, -0.1);
  const close = viewOf("close", face, 1);
  expect(close.look.x).toBe(0.3);
  expect(close.from.z).toBeLessThan(viewOf("half", face, 1).from.z);
});

it("fills a tall panel beside a chat: shoulders in, face in the upper part", () => {
  const face = new THREE.Vector3(0, 0.6, 0);
  for (const aspect of [0.25, 0.4, 0.6, 1.3]) {
    const { from, look } = viewOf("beside", face, aspect);
    const half = from.z * Math.tan(THREE.MathUtils.degToRad(FIELD / 2));
    expect(half * aspect).toBeGreaterThan(0.2);
    const up = (face.y - look.y) / half;
    expect(up).toBeGreaterThan(0.3);
    expect(up).toBeLessThan(0.6);
  }
});
