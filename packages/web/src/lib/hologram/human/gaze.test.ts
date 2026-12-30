import { readFileSync } from "node:fs";
import * as THREE from "three";
import { expect, it } from "vitest";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import {
  BROW_POINT,
  createGaze,
  eyeTurns,
  type Glance,
  type Look,
  REACH,
  turnsOf,
} from "./gaze";
import { PART, readModel } from "./model";

const FRAME = 1 / 30;
function watcher(changes: Partial<Glance> = {}) {
  const gaze = createGaze();
  let time = 0;
  return (state: AgentVisualState, seconds: number, viewer: Look) => {
    const seen: Look[] = [];
    for (let t = 0; t < seconds; t += FRAME) {
      time += FRAME;
      const look = gaze({
        time,
        delta: FRAME,
        state,
        viewer,
        away: 1,
        down: 0,
        ...changes,
      });
      seen.push({ ...look });
    }
    return seen;
  };
}
const AHEAD = { yaw: 0, pitch: 0 };
const off = ({ yaw, pitch }: Look) => Math.hypot(yaw, pitch);
const share = (looks: Look[], test: (look: Look) => boolean) =>
  looks.filter(test).length / looks.length;

it("never turns the eyes further than they go", () => {
  const play = watcher({ away: 3, down: 0.5 });
  const looks = [
    ...play("thinking", 20, { yaw: 2, pitch: 1 }),
    ...play("listening", 20, { yaw: -2, pitch: -1 }),
  ];
  for (const { yaw, pitch } of looks) {
    expect(Math.abs(yaw)).toBeLessThanOrEqual(REACH.yaw + 1e-9);
    expect(Math.abs(pitch)).toBeLessThanOrEqual(REACH.pitch + 1e-9);
  }
});

it("looks at the other person while listening, and away while thinking", () => {
  const play = watcher();
  const viewer = { yaw: 0.2, pitch: -0.05 };
  const at = ({ yaw, pitch }: Look) =>
    Math.hypot(yaw - viewer.yaw, pitch - viewer.pitch) < 0.05;
  expect(share(play("listening", 40, viewer), at)).toBeGreaterThan(0.75);
  expect(share(play("thinking", 40, viewer), at)).toBeLessThan(0.4);
});

it("comes back to the other person when it starts to speak", () => {
  const play = watcher();
  for (let i = 0; i < 10; i++) {
    expect(off(play("thinking", 0.5, AHEAD).at(-1) ?? AHEAD)).toBeGreaterThan(
      0.1,
    );
    expect(off(play("speaking", 0.3, AHEAD).at(-1) ?? AHEAD)).toBeLessThan(
      0.05,
    );
  }
});

it("casts the eyes down for a feeling that does", () => {
  const looks = watcher({ down: 0.2, away: 0 })("listening", 10, AHEAD);
  expect(share(looks, ({ pitch }) => pitch < -0.1)).toBeGreaterThan(0.95);
});

it("makes a look of the shapes that turn the eyes, and only the eyes", () => {
  expect(turnsOf({ yaw: REACH.yaw, pitch: -REACH.pitch / 2 })).toEqual([
    1, 0, 0, 0.5,
  ]);
  const { buffer } = new Uint8Array(
    readFileSync("public/holograms/head-2.bin"),
  );
  const model = readModel(buffer);
  const [left, right, up, down] = eyeTurns(model, model.base);
  const middle = (part: number, shape: THREE.BufferAttribute) => {
    const sum = new THREE.Vector3();
    let n = 0;
    model.part.forEach((p, i) => {
      if (p !== part) return;
      sum.add(new THREE.Vector3().fromBufferAttribute(shape, i));
      n++;
    });
    return sum.divideScalar(n);
  };
  expect(middle(PART.pupil, left).x).toBeGreaterThan(0.003);
  expect(middle(PART.pupil, right).x).toBeLessThan(-0.003);
  expect(middle(PART.pupil, up).y).toBeGreaterThan(0.002);
  expect(middle(PART.pupil, down).y).toBeLessThan(-0.002);
  for (const shape of [left, right, up, down]) {
    expect(middle(PART.skin, shape).length()).toBe(0);
  }
  // An eye keeps its size: a turned point is as far from the middle as before.
  const at = new THREE.Vector3();
  const moved = new THREE.Vector3();
  const centre = BROW_POINT.clone().setX(0.03085);
  model.part.forEach((p, i) => {
    at.fromArray(model.base, i * 3);
    if (p !== PART.pupil || at.x < 0) return;
    moved.fromBufferAttribute(left, i).add(at);
    expect(moved.distanceTo(centre)).toBeCloseTo(at.distanceTo(centre), 5);
  });
});
