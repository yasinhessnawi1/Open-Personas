import { readFileSync } from "node:fs";
import type * as THREE from "three";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { PEOPLE } from "./look";
import { createHologram } from "./scene";

const gl = {
  loop: null as ((now: number) => void) | null,
  camera: null as THREE.PerspectiveCamera | null,
};
vi.mock("three", async (original) => ({
  ...(await original<typeof import("three")>()),
  WebGLRenderer: class {
    setPixelRatio() {}
    setSize() {}
    setAnimationLoop(loop: typeof gl.loop) {
      gl.loop = loop;
    }
    render(_: unknown, camera: THREE.PerspectiveCamera) {
      gl.camera = camera.clone();
    }
    dispose() {}
    forceContextLoss() {}
  },
}));

beforeEach(() => {
  gl.loop = null;
  vi.stubGlobal(
    "fetch",
    async (url: string) =>
      new Response(new Uint8Array(readFileSync(`public${url}`))),
  );
});
afterEach(() => vi.unstubAllGlobals());

async function start(still: boolean) {
  const scene = createHologram(document.createElement("canvas"), {
    hologram: { figure: "human", look: PEOPLE[1] },
    color: [0.3, 0.7, 1],
    still,
    body: "call",
    getLevel: () => 0.4,
  });
  scene.resize(512, 480);
  await scene.ready;
  let now = 0;
  const far = () => gl.camera?.position.z ?? 0;
  const play = (seconds: number) => {
    const seen = [];
    for (let t = 0; t < seconds; t += 0.04) {
      now += 40;
      gl.loop?.(now);
      seen.push(far());
    }
    return seen;
  };
  return { scene, far, play };
}

it("moves the camera by itself in a call", async () => {
  const { scene, play } = await start(false);
  const greeting = play(2);
  expect(Math.min(...greeting)).toBeGreaterThan(4);
  scene.setState("speaking");
  const distances = play(25);
  expect(Math.min(...distances)).toBeLessThan(1.7); // came close
  expect(distances.at(24)).toBeLessThan(4); // within a second
  scene.dispose();
});

it("stands still from head to shoes under reduced motion", async () => {
  const { scene, far } = await start(true);
  expect(gl.loop).toBeNull();
  const before = far();
  expect(before).toBeGreaterThan(4);
  scene.setState("thinking");
  scene.setState("speaking");
  expect(far()).toBeCloseTo(before, 5);
  scene.dispose();
});
