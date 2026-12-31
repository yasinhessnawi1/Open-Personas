import { readFileSync } from "node:fs";
import * as THREE from "three";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { hologramColors } from "../colors";
import { chance, HAIR_STYLES, newFace, PEOPLE, TOPS } from "../look";
import { createUniforms } from "../material";
import type { FigureFrame } from "../shapes";
import { Mood } from "./feelings";

const fetched = vi.fn(
  async (url: string) =>
    new Response(new Uint8Array(readFileSync(`public${url}`))),
);
const signal = new AbortController().signal;
let createBust: typeof import("./body").createBust;

beforeEach(async () => {
  vi.resetModules();
  fetched.mockClear();
  vi.stubGlobal("fetch", fetched);
  ({ createBust } = await import("./body"));
});
afterEach(() => vi.unstubAllGlobals());

const frame = (changes: Partial<FigureFrame> = {}): FigureFrame => ({
  time: 0.5,
  delta: 1,
  level: 0,
  state: "speaking",
  ...changes,
});

function meshesOf(object: THREE.Object3D): THREE.Mesh[] {
  const found: THREE.Mesh[] = [];
  object.traverse((child) => {
    if (child instanceof THREE.Mesh) found.push(child);
  });
  return found;
}

/** The face's shapes now, by name. */
async function shapesOf(object: THREE.Object3D) {
  const { loadModel } = await import("./model");
  const { shapes } = await loadModel();
  const face = meshesOf(object).find((mesh) => mesh.morphTargetInfluences);
  const values = face?.morphTargetInfluences ?? [];
  return Object.fromEntries(shapes.map((name, i) => [name, values[i]]));
}

it("opens, widens and rounds the mouth with the sound", async () => {
  const { object, tick } = await createBust(
    PEOPLE[0],
    createUniforms(hologramColors("p")),
    signal,
  );
  tick(frame({ level: 0.8, mouth: { open: 0.9, wide: 0.8 } }));
  const wide = await shapesOf(object);
  tick(frame({ level: 0.8, mouth: { open: 0.3, wide: -0.8 } }));
  const round = await shapesOf(object);
  expect(wide.jaw).toBeGreaterThan(round.jaw + 0.3);
  expect(wide.wide).toBeGreaterThan(0.3);
  expect(wide.round).toBe(0);
  expect(round.round).toBeGreaterThan(0.4);
  tick(frame({ state: "listening" }));
  expect((await shapesOf(object)).jaw).toBe(0);
});

it("speaks along with a text chat, which has no sound", async () => {
  const { object, tick } = await createBust(
    PEOPLE[1],
    createUniforms(hologramColors("p")),
    signal,
  );
  tick(frame({ level: 0.7 }));
  expect((await shapesOf(object)).jaw).toBeGreaterThan(0.4);
});

it("draws every hair style and top with points it has", async () => {
  const face = newFace(chance(3));
  for (const [i, hair] of HAIR_STYLES.entries()) {
    const look = { face, hair, top: TOPS[i % TOPS.length], shoulders: 1 };
    const { object } = await createBust(
      look,
      createUniforms(hologramColors("p")),
      signal,
    );
    for (const { geometry } of meshesOf(object)) {
      const position = geometry.getAttribute("position");
      const index = geometry.getIndex();
      expect(position.array.every(Number.isFinite)).toBe(true);
      let highest = 0;
      for (const k of index?.array ?? []) highest = Math.max(highest, k);
      expect(highest).toBeLessThan(position.count);
    }
  }
  // Every person on the page shares one download of the head and one of the body.
  expect(fetched).toHaveBeenCalledTimes(2);
}, 30_000);

it("keeps long hair out of the face", async () => {
  const { object } = await createBust(
    PEOPLE[0],
    createUniforms(hologramColors("p")),
    signal,
  );
  const hair = meshesOf(object).find(
    (mesh) =>
      mesh.geometry.getAttribute("strand") &&
      mesh.geometry.getAttribute("position").count > 10_000,
  );
  const points = hair?.geometry.getAttribute("position");
  let before = 0;
  for (let i = 0; i < (points?.count ?? 0); i++) {
    const [x, y, z] = [points?.getX(i), points?.getY(i), points?.getZ(i)];
    if (x === undefined || y === undefined || z === undefined) continue;
    if (Math.abs(x) < 0.03 && y > 0.2 && y < 0.3 && z > 0.05) before++;
  }
  expect(points?.count).toBeGreaterThan(10_000);
  expect(before).toBe(0);
});

it("tries the download again after it failed once", async () => {
  const { loadModel } = await import("./model");
  fetched.mockResolvedValueOnce(new Response(null, { status: 503 }));
  await expect(loadModel()).rejects.toThrow("503");
  await expect(loadModel()).resolves.toBeDefined();
});

it("stops waiting for the download when the figure goes away", async () => {
  fetched.mockImplementationOnce(() => new Promise(() => {}));
  const gone = new AbortController();
  const making = createBust(
    PEOPLE[0],
    createUniforms(hologramColors("p")),
    gone.signal,
  );
  gone.abort();
  await expect(making).rejects.toThrow();
});

it("builds nothing for a figure that has gone away", async () => {
  await expect(
    createBust(
      PEOPLE[0],
      createUniforms(hologramColors("p")),
      AbortSignal.abort(),
    ),
  ).rejects.toThrow();
});

it("is as near as before, with the body under the head", async () => {
  const uniforms = createUniforms(hologramColors("p"));
  const floor = uniforms.floor.value.clone();
  const figure = await createBust(PEOPLE[1], uniforms, signal, 0.2);
  figure.tick(frame({ state: "listening" }));
  figure.object.updateMatrixWorld(true);
  const face = meshesOf(figure.object).find((m) => m.morphTargetInfluences);
  const { y } = new THREE.Vector3(0, 0.3, 0).applyMatrix4(
    (face as THREE.Mesh).matrixWorld,
  );
  expect(y).toBeCloseTo(0.21, 1);
  // It fades out below the chest, and nobody can send it for a walk.
  expect(uniforms.floor.value).toEqual(floor);
  expect("body" in figure).toBe(false);
});

it("cuts four different tops from one", async () => {
  const { dress } = await import("./dress");
  const { loadBody } = await import("./skeleton");
  const { parts } = await loadBody();
  const from = parts.top.getAttribute("position").array.slice();
  const made = TOPS.map((top) => dress(parts.top, top));
  expect(parts.top.getAttribute("position").array).toEqual(from);
  const shapes = made.map((g) =>
    Array.from(g.getAttribute("position").array).reduce(
      (sum, v) => sum + Math.abs(v),
      0,
    ),
  );
  expect(new Set(shapes).size).toBe(TOPS.length);
  for (const g of made) {
    // Never so far that it leaves the body.
    const at = g.getAttribute("position").array;
    expect(at.every((v, i) => Math.abs(v - from[i]) < 0.011)).toBe(true);
  }
});

it.each(["long", "bob"] as const)(
  "closes %s hair at the back",
  async (hair) => {
    const { loadModel, headPoints } = await import("./model");
    const threads = await import("./hair");
    const model = await loadModel();
    const points = headPoints(model, PEOPLE[0].face);
    const skin = new THREE.BufferGeometry();
    skin.setAttribute("position", new THREE.BufferAttribute(points, 3));
    skin.setIndex(new THREE.BufferAttribute(model.index, 1));
    skin.computeVertexNormals();
    const normals = skin.getAttribute("normal").array as Float32Array;
    const at = threads
      .hair(model, points, normals, hair)
      ?.getAttribute("position").array as Float32Array;
    // Hair in each strip of a centimetre behind the head, below the crown.
    const strips = Array(9).fill(0);
    for (let i = 0; i < at.length; i += 3) {
      const strip = Math.round(at[i] * 100) + 4;
      if (at[i + 2] < -0.05 && at[i + 1] < 0.3 && at[i + 1] > 0.23) {
        if (strip in strips) strips[strip]++;
      }
    }
    expect(Math.min(...strips)).toBeGreaterThan(Math.max(...strips) * 0.2);
  },
);

it("shows a feeling on the face, and leaves the lips to speech", async () => {
  const { object, tick } = await createBust(
    PEOPLE[0],
    createUniforms(hologramColors("p")),
    signal,
  );
  const mood = new Mood();
  mood.feel("joy");
  for (let i = 0; i < 30; i++) mood.tick(1 / 30);
  tick(frame({ state: "listening", mood }));
  const glad = await shapesOf(object);
  expect(glad.smile).toBeGreaterThan(1.5);
  expect(glad.squint).toBeGreaterThan(0.5);
  tick(frame({ level: 0.8, mouth: { open: 0.9, wide: 0 }, mood }));
  const talking = await shapesOf(object);
  expect(talking.smile).toBeLessThan(glad.smile * 0.6);
  expect(talking.jaw).toBeGreaterThan(0.7);
});

it("bends the eyebrows with the skin under them", async () => {
  const { object, tick } = await createBust(
    PEOPLE[0],
    createUniforms(hologramColors("p")),
    signal,
  );
  const mood = new Mood();
  mood.feel("sadness");
  for (let i = 0; i < 60; i++) mood.tick(1 / 30);
  tick(frame({ state: "listening", mood }));
  const brows = meshesOf(object).find(
    (m) => m.geometry.getAttribute("strand") && m.morphTargetInfluences,
  );
  expect(brows?.morphTargetInfluences?.[0]).toBeGreaterThan(1.5);
  const [sad] = brows?.geometry.morphAttributes.position ?? [];
  const at = brows?.geometry.getAttribute("position");
  let inner = 0;
  for (let i = 0; i < (at?.count ?? 0); i++) {
    if (Math.abs(at?.getX(i) ?? 1) < 0.018)
      inner = Math.max(inner, sad.getY(i));
  }
  expect(inner).toBeGreaterThan(0.003); // the inner ends go up
});

it("turns its eyes and its head to where you are", async () => {
  const { object, tick } = await createBust(
    PEOPLE[0],
    createUniforms(hologramColors("p")),
    signal,
  );
  const { shapes } = await (await import("./model")).loadModel();
  const face = meshesOf(object).find((m) => m.morphTargetInfluences);
  const looking = (x: number) => {
    const viewer = new THREE.Vector3(x, 0.2, 3);
    for (let i = 0; i < 40; i++) {
      tick(
        frame({ time: 1 + i / 30, delta: 1 / 30, state: "speaking", viewer }),
      );
      object.updateMatrixWorld(true);
    }
    const [left, right] = (face?.morphTargetInfluences ?? []).slice(
      shapes.length,
    );
    return { left, right, head: face?.parent?.rotation.y ?? 0 };
  };
  const one = looking(2);
  expect(one.left).toBeGreaterThan(0.2);
  expect(one.right).toBe(0);
  expect(one.head).toBeGreaterThan(0.2);
  const other = looking(-2);
  expect(other.right).toBeGreaterThan(0.2);
  expect(other.head).toBeLessThan(-0.2);
});

it("keeps the old face when nobody says where they are or what it feels", async () => {
  const { object, tick } = await createBust(
    PEOPLE[0],
    createUniforms(hologramColors("p")),
    signal,
  );
  tick(frame({ time: 1, state: "listening" }));
  const face = meshesOf(object).find((m) => m.morphTargetInfluences);
  // The ten shapes there were, then the ones that only a feeling or a look uses.
  const shown = face?.morphTargetInfluences ?? [];
  expect(shown).toHaveLength(19);
  expect(shown.slice(10).every((value) => value === 0)).toBe(true);
  expect(shown[5]).toBeCloseTo(0.45, 5); // smile
  expect(face?.parent?.rotation.y).toBeCloseTo(Math.sin(0.43) * 0.05, 1);
});
