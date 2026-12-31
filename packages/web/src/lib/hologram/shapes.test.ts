import { readFileSync } from "node:fs";
import * as THREE from "three";
import { afterEach, describe, expect, it, vi } from "vitest";
import { hologramColors } from "./colors";
import { createUniforms } from "./material";
import { loadPerson } from "./person";
import { createOak, createRobot, createStar, type Figure } from "./shapes";

afterEach(() => vi.unstubAllGlobals());

function serve(status = 200) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      status === 200
        ? new Response(readFileSync("public/holograms/person.bin"))
        : new Response(null, { status }),
    ),
  );
}

const person = () => {
  serve();
  return loadPerson(
    createUniforms(hologramColors("p")),
    new AbortController().signal,
  );
};
const FIGURES: [string, () => Figure | Promise<Figure>][] = [
  ["robot", () => createRobot(createUniforms(hologramColors("p")))],
  ["oak", () => createOak(createUniforms(hologramColors("p")))],
  ["star", () => createStar(createUniforms(hologramColors("p")))],
  ["person", person],
];

function run(
  figure: Figure,
  level: number,
  state: "listening" | "thinking" | "speaking",
) {
  for (let i = 0; i < 60; i++) {
    figure.tick({ time: 1 + i / 60, delta: 1 / 60, level, state });
  }
}

/** Everything a viewer could see change: placement, shape and brightness. */
function look(figure: Figure): string {
  const seen: unknown[] = [];
  figure.object.updateMatrixWorld(true);
  figure.object.traverse((object) => {
    seen.push(object.matrixWorld.elements.map((v) => v.toFixed(4)));
    if (object instanceof THREE.Mesh) {
      seen.push(object.morphTargetInfluences?.map((v) => v.toFixed(3)));
      const gain = (object.material as THREE.ShaderMaterial).uniforms.gain;
      seen.push(gain.value.toFixed(3));
      seen.push(object.geometry.attributes.position.getX(7).toFixed(4));
    }
  });
  return JSON.stringify(seen);
}

describe.each(FIGURES)("the %s", (_name, create) => {
  it("stands inside the picture", async () => {
    const figure = await create();
    run(figure, 0.8, "speaking");
    figure.object.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(figure.object);
    expect(box.max.y).toBeGreaterThan(0.3);
    expect(box.max.y).toBeLessThan(0.9);
    expect(box.max.x - box.min.x).toBeGreaterThan(0.5);
    expect(box.max.x - box.min.x).toBeLessThan(2.5);
  });

  it("moves with the voice", async () => {
    const quiet = await create();
    const loud = await create();
    run(quiet, 0, "speaking");
    run(loud, 0.8, "speaking");
    expect(look(loud)).not.toBe(look(quiet));
  });
});

describe("the person", () => {
  it("opens the mouth when speaking and closes it after", async () => {
    const figure = await person();
    const mouth = () => {
      let open = 0;
      figure.object.traverse((object) => {
        if (object instanceof THREE.Mesh) {
          open = Math.max(open, object.morphTargetInfluences?.[9] ?? 0);
        }
      });
      return open; // the skin's tenth shape is viseme_aa
    };
    run(figure, 0.8, "speaking");
    expect(mouth()).toBeGreaterThan(0.5);
    run(figure, 0, "listening");
    expect(mouth()).toBeLessThan(0.3);
  });

  it("fails loudly when its file is missing", async () => {
    serve(404);
    await expect(
      loadPerson(
        createUniforms(hologramColors("p")),
        new AbortController().signal,
      ),
    ).rejects.toThrow("404");
  });
});
