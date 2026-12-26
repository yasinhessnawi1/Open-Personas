import { readFileSync } from "node:fs";
import * as THREE from "three";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { PEOPLE } from "../look";
import { createUniforms } from "../material";
import type { FigureFrame } from "../shapes";

const HOLOGRAM = { figure: "human", look: PEOPLE[1] } as const;
const signal = new AbortController().signal;
let bodyLoads = true;
const fetched = vi.fn(async (url: string) => {
  if (url.endsWith("body.bin") && !bodyLoads) {
    return new Response(null, { status: 404 });
  }
  return new Response(new Uint8Array(readFileSync(`public${url}`)));
});
let buildFigure: typeof import("../build").buildFigure;

beforeEach(async () => {
  vi.resetModules();
  bodyLoads = true;
  fetched.mockClear();
  vi.stubGlobal("fetch", fetched);
  ({ buildFigure } = await import("../build"));
});
afterEach(() => vi.unstubAllGlobals());

async function whole() {
  const figure = await buildFigure(
    HOLOGRAM,
    createUniforms(),
    signal,
    0.2,
    true,
  );
  if (!figure.body) throw new Error("no body");
  const bones = new Map<string, THREE.Vector3>();
  let time = 0;
  /** Plays some seconds and tells where the joints are then. */
  const play = (seconds: number, changes: Partial<FigureFrame> = {}) => {
    const delta = 1 / 30;
    for (let t = 0; t < seconds; t += delta) {
      time += delta;
      figure.tick({ time, delta, level: 0, state: "listening", ...changes });
    }
    let skeleton: THREE.Skeleton | undefined;
    figure.object.traverse((child) => {
      if (child instanceof THREE.SkinnedMesh) skeleton = child.skeleton;
    });
    // In the order of the file; the names are read from it.
    names.forEach((name, i) => {
      const place = skeleton?.bones[i].getWorldPosition(new THREE.Vector3());
      if (place) bones.set(name, place);
    });
    return (name: string) => bones.get(name) as THREE.Vector3;
  };
  const { loadBody } = await import("./skeleton");
  const names = (await loadBody()).joints.map(({ name }) => name);
  return { figure, body: figure.body, play };
}

it("stands with its arms down, on both feet, looking ahead", async () => {
  const { body, play } = await whole();
  const at = play(1);
  for (const side of ["right", "left"]) {
    expect(at(`${side}_hand`).y).toBeLessThan(at(`${side}_elbow`).y);
    expect(at(`${side}_elbow`).y).toBeLessThan(at(`${side}_arm`).y);
    expect(at(`${side}_foot`).y).toBeLessThan(at(`${side}_knee`).y);
  }
  expect(at("right_foot").y).toBeCloseTo(at("left_foot").y, 1);
  expect(body.face().y).toBeGreaterThan(at("neck").y);
  expect(Math.abs(body.face().x)).toBeLessThan(0.05);
});

it("walks to where it is sent and stops there, with a foot on the floor", async () => {
  const { body, play } = await whole();
  const stand = play(0.5);
  const floor = Math.min(stand("right_foot").y, stand("left_foot").y);
  body.walkTo(0.5, -0.2);
  let apart = 0;
  for (let i = 0; i < 40; i++) {
    const at = play(0.1);
    const feet = [at("right_foot"), at("left_foot")];
    expect(Math.min(feet[0].y, feet[1].y)).toBeCloseTo(floor, 3);
    apart = Math.max(apart, feet[0].distanceTo(feet[1]));
  }
  expect(apart).toBeGreaterThan(0.3); // it took steps
  const { x, z } = body.face();
  expect(x).toBeGreaterThan(0.38);
  expect(z).toBeLessThan(0);
  play(2);
  expect(body.face().x).toBeCloseTo(x, 1);
});

it("lifts its hand to wave and lets it down again", async () => {
  const { body, play } = await whole();
  body.act("wave");
  let at = play(1.5);
  expect(at("right_hand").y).toBeGreaterThan(at("right_arm").y);
  expect(at("left_hand").y).toBeLessThan(at("left_elbow").y);
  body.act("none");
  at = play(2);
  expect(at("right_hand").y).toBeLessThan(at("right_elbow").y);
});

it("shows head and shoulders when the body does not load", async () => {
  bodyLoads = false;
  const uniforms = createUniforms();
  const before = uniforms.floor.value.clone();
  const figure = await buildFigure(HOLOGRAM, uniforms, signal, 0.2, true);
  expect(figure.body).toBeUndefined();
  expect(uniforms.floor.value).toEqual(before);
  figure.tick({ time: 1, delta: 1, level: 0, state: "listening" });
});

it("loads the body only for a whole person, and once for all of them", async () => {
  const urls = () => fetched.mock.calls.map(([url]) => url);
  await buildFigure(HOLOGRAM, createUniforms(), signal, 0.2);
  expect(urls()).toEqual(["/holograms/head.bin"]);
  await buildFigure({ figure: "oak" }, createUniforms(), signal, 0.2, true);
  expect(urls()).toHaveLength(1);
  await whole();
  await whole();
  expect(urls()).toEqual(["/holograms/head.bin", "/holograms/body.bin"]);
});

it("stops when it is no longer wanted", async () => {
  const gone = AbortSignal.abort(new Error("gone"));
  await expect(
    buildFigure(HOLOGRAM, createUniforms(), gone, 0.2, true),
  ).rejects.toThrow("gone");
});
