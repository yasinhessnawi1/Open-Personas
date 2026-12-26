import { readFileSync } from "node:fs";
import * as THREE from "three";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { chance, HAIR_STYLES, newFace, PEOPLE, TOPS } from "../look";
import { createUniforms } from "../material";
import type { FigureFrame } from "../shapes";

const file = readFileSync("public/holograms/head.bin");
const fetched = vi.fn(async () => new Response(new Uint8Array(file)));
const signal = new AbortController().signal;
let createHuman: typeof import("./human").createHuman;

beforeEach(async () => {
  vi.resetModules();
  fetched.mockClear();
  vi.stubGlobal("fetch", fetched);
  ({ createHuman } = await import("./human"));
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
  const { object, tick } = await createHuman(
    PEOPLE[0],
    createUniforms(),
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
  const { object, tick } = await createHuman(
    PEOPLE[1],
    createUniforms(),
    signal,
  );
  tick(frame({ level: 0.7 }));
  expect((await shapesOf(object)).jaw).toBeGreaterThan(0.4);
});

it("draws every hair style and top with points it has", async () => {
  const face = newFace(chance(3));
  for (const [i, hair] of HAIR_STYLES.entries()) {
    const look = { face, hair, top: TOPS[i % TOPS.length], shoulders: 1 };
    const { object } = await createHuman(look, createUniforms(), signal);
    for (const { geometry } of meshesOf(object)) {
      const position = geometry.getAttribute("position");
      const index = geometry.getIndex();
      expect(position.array.every(Number.isFinite)).toBe(true);
      let highest = 0;
      for (const k of index?.array ?? []) highest = Math.max(highest, k);
      expect(highest).toBeLessThan(position.count);
    }
  }
  // Every person on the page shares one download.
  expect(fetched).toHaveBeenCalledOnce();
}, 30_000);

it("keeps long hair out of the face", async () => {
  const { object } = await createHuman(PEOPLE[0], createUniforms(), signal);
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
  fetched.mockResolvedValueOnce(new Response(null, { status: 503 }));
  const make = () => createHuman(PEOPLE[0], createUniforms(), signal);
  await expect(make()).rejects.toThrow("503");
  await expect(make()).resolves.toBeDefined();
});

it("stops waiting for the download when the figure goes away", async () => {
  fetched.mockImplementationOnce(() => new Promise(() => {}));
  const gone = new AbortController();
  const making = createHuman(PEOPLE[0], createUniforms(), gone.signal);
  gone.abort();
  await expect(making).rejects.toThrow();
});

it("builds nothing for a figure that has gone away", async () => {
  await expect(
    createHuman(PEOPLE[0], createUniforms(), AbortSignal.abort()),
  ).rejects.toThrow();
});
