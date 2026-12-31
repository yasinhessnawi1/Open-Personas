import { readFileSync } from "node:fs";
import * as THREE from "three";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { hologramColors } from "../colors";
import { PEOPLE, TOPS } from "../look";
import { createUniforms } from "../material";
import type { FigureFrame } from "../shapes";
import { Mood } from "./feelings";

const HOLOGRAM = { figure: "human", look: PEOPLE[1] } as const;
const signal = new AbortController().signal;
let bodyLoads = true;
const serve = async (url: string) => {
  if (url.endsWith("body-2.bin") && !bodyLoads) {
    return new Response(null, { status: 404 });
  }
  return new Response(new Uint8Array(readFileSync(`public${url}`)));
};
const fetched = vi.fn(serve);
let buildFigure: typeof import("../build").buildFigure;

beforeEach(async () => {
  vi.resetModules();
  bodyLoads = true;
  fetched.mockReset();
  fetched.mockImplementation(serve);
  vi.stubGlobal("fetch", fetched);
  ({ buildFigure } = await import("../build"));
});
afterEach(() => vi.unstubAllGlobals());

async function whole() {
  const figure = await buildFigure(
    HOLOGRAM,
    createUniforms(hologramColors("p")),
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

it.each([true, false])(
  "shows the head when the body does not load (whole: %s)",
  async (whole) => {
    bodyLoads = false;
    const uniforms = createUniforms(hologramColors("p"));
    const before = uniforms.floor.value.clone();
    const figure = await buildFigure(HOLOGRAM, uniforms, signal, 0.2, whole);
    expect(figure.body).toBeUndefined();
    expect(uniforms.floor.value).toEqual(before);
    figure.tick({ time: 1, delta: 1, level: 0, state: "listening" });
    let faces = 0;
    figure.object.traverse((child) => {
      if (child instanceof THREE.Mesh && child.morphTargetInfluences) faces++;
    });
    expect(faces).toBeGreaterThan(0);
  },
);

it("loads the head and the body once for everyone, and only for people", async () => {
  await buildFigure(
    { figure: "oak" },
    createUniforms(hologramColors("p")),
    signal,
    0.2,
    true,
  );
  expect(fetched).not.toHaveBeenCalled();
  await buildFigure(HOLOGRAM, createUniforms(hologramColors("p")), signal, 0.2);
  await whole();
  await whole();
  const urls = fetched.mock.calls.map(([url]) => url);
  expect(urls.sort()).toEqual([
    "/holograms/body-2.bin",
    "/holograms/head-2.bin",
  ]);
});

it("stops when it is no longer wanted", async () => {
  const gone = AbortSignal.abort(new Error("gone"));
  await expect(
    buildFigure(HOLOGRAM, createUniforms(hologramColors("p")), gone, 0.2, true),
  ).rejects.toThrow("gone");
});

it("asks once for a head that does not come, and shows nobody", async () => {
  fetched.mockImplementation(async () => new Response(null, { status: 404 }));
  await expect(
    buildFigure(HOLOGRAM, createUniforms(hologramColors("p")), signal, 0.2),
  ).rejects.toThrow("head-2.bin");
  expect(fetched).toHaveBeenCalledTimes(2);
});

it("dresses each person in their own top, near and far", async () => {
  const { loadBody } = await import("./skeleton");
  const { FABRICS } = await import("./fabric");
  const { parts } = await loadBody();
  const worn = async (top: (typeof TOPS)[number], whole: boolean) => {
    const look = { ...PEOPLE[1], hair: "bald", top } as const;
    const person = { figure: "human", look } as const;
    const { object } = await buildFigure(
      person,
      createUniforms(hologramColors("p")),
      signal,
      0.2,
      whole,
    );
    const names = new Set<string>();
    const fabrics = new Set<number>();
    object.traverse((child) => {
      if (!(child instanceof THREE.Mesh)) return;
      for (const [name, part] of Object.entries(parts)) {
        if (child.geometry === part) names.add(name);
      }
      const { FABRIC } = child.material.defines;
      if (FABRIC !== undefined) fabrics.add(FABRIC);
    });
    return { names: [...names].sort(), fabrics };
  };
  const extra = {
    round: ["arms"],
    roll: [],
    shirt: ["shirt"],
    hoodie: ["hoodie"],
  };
  for (const top of TOPS) {
    const near = await worn(top, false);
    expect(near.names).toEqual(extra[top]);
    expect(near.fabrics).toContain(FABRICS[top]);
    const far = await worn(top, true);
    expect(far.names).toEqual([...extra[top], "hands", "legs", "shoes"].sort());
    for (const cloth of [top, "legs", "shoes"] as const) {
      expect(far.fabrics).toContain(FABRICS[cloth]);
    }
  }
});

it("opens up when proud and closes when sad", async () => {
  const width = async (feeling: "pride" | "sadness") => {
    const { play } = await whole();
    const mood = new Mood();
    mood.feel(feeling);
    for (let i = 0; i < 90; i++) mood.tick(1 / 30);
    const at = play(2, { mood });
    return at("right_hand").distanceTo(at("left_hand"));
  };
  expect(await width("pride")).toBeGreaterThan((await width("sadness")) + 0.1);
});
