import { readFileSync } from "node:fs";
import type * as THREE from "three";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { hologramColors } from "./colors";
import { PEOPLE } from "./look";
import { createHologram } from "./scene";

const gl = {
  loop: null as ((now: number) => void) | null,
  camera: null as THREE.PerspectiveCamera | null,
  scene: null as THREE.Scene | null,
};
vi.mock("three", async (original) => ({
  ...(await original<typeof import("three")>()),
  WebGLRenderer: class {
    setPixelRatio() {}
    setSize() {}
    setAnimationLoop(loop: typeof gl.loop) {
      gl.loop = loop;
    }
    render(scene: THREE.Scene, camera: THREE.PerspectiveCamera) {
      gl.scene = scene;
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

/** The place of the smile among the shapes of the face. */
const SMILE = 5;
function face(): THREE.Mesh | undefined {
  let found: THREE.Mesh | undefined;
  gl.scene?.traverse((child) => {
    const mesh = child as THREE.Mesh;
    // The eyebrows have shapes too, but fewer.
    if ((mesh.morphTargetInfluences?.length ?? 0) > 10) found ??= mesh;
  });
  return found;
}

async function start(still: boolean) {
  const scene = createHologram(document.createElement("canvas"), {
    hologram: { figure: "human", look: PEOPLE[1] },
    colors: hologramColors("p"),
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

it("shows a feeling, and only while it is drawn", async () => {
  const { scene, play } = await start(false);
  const smile = () => face()?.morphTargetInfluences?.[SMILE] ?? 0;
  play(3);
  const calm = smile();
  scene.feel("joy");
  play(1);
  expect(smile()).toBeGreaterThan(calm + 1);
  scene.setVisible(false);
  expect(gl.loop).toBeNull();
  scene.dispose();
});

it("keeps a still picture calm, with its eyes ahead", async () => {
  const { scene } = await start(true);
  const before = [...(face()?.morphTargetInfluences ?? [])];
  scene.feel("surprise");
  scene.setState("listening");
  expect(face()?.morphTargetInfluences).toHaveLength(19);
  expect(face()?.morphTargetInfluences?.slice(10)).toEqual(before.slice(10));
  expect(before.slice(10).every((value) => value === 0)).toBe(true);
  scene.dispose();
});

it("keeps its eyes on you when you turn it", async () => {
  const { scene, play } = await start(false);
  /** The shapes that turn the eyes come last: left, right, up, down. */
  const sideways = () => {
    const [left, right] = face()?.morphTargetInfluences?.slice(15) ?? [];
    return left - right;
  };
  const average = () => {
    let sum = 0;
    for (let i = 0; i < 50; i++) {
      play(0.05);
      sum += sideways();
    }
    return sum / 50;
  };
  play(3);
  // Turned to its left, it looks to its right, and the other way round.
  scene.turn(0.6);
  expect(average()).toBeLessThan(-0.2);
  scene.turn(-1.2);
  expect(average()).toBeGreaterThan(0.2);
  scene.dispose();
});

/** Every light in the picture, by the colour it is drawn in. */
function lights(): Set<string> {
  const found = new Set<string>();
  gl.scene?.traverse((child) => {
    const { material } = child as THREE.Mesh<never, THREE.ShaderMaterial>;
    const tint = material?.uniforms?.tint?.value;
    if (tint) found.add(tint.toArray().join());
  });
  return found;
}

it("draws skin, hair and clothes in lights of their own", async () => {
  const { play } = await start(false);
  play(0.1);
  const { skin, hair, cloth } = hologramColors("p");
  expect(lights()).toEqual(
    new Set([skin, hair, cloth].map(({ tint }) => tint.join())),
  );
});

it("turns a figure without a body also beside a chat, all of it in view", async () => {
  const scene = createHologram(document.createElement("canvas"), {
    hologram: { figure: "robot" },
    colors: hologramColors("p"),
    still: false,
    body: "chat",
  });
  scene.resize(300, 800);
  await scene.ready;
  const turns = [];
  for (let now = 0; now < 20_000; now += 40) {
    gl.loop?.(now);
    turns.push(gl.scene?.children[0].rotation.y ?? 0);
  }
  expect(Math.max(...turns)).toBeGreaterThan(0.25);
  expect(Math.min(...turns)).toBeLessThan(-0.25);
  // The widest, a star, reaches 0.72 to each side: none of it may be cut off.
  const { fov = 0, aspect = 0, position } = gl.camera ?? {};
  const half = Math.tan((fov * Math.PI) / 360) * aspect * (position?.z ?? 0);
  expect(half).toBeGreaterThan(0.72);
});
