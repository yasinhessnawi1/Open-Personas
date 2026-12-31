import * as THREE from "three";
import { describe, expect, it } from "vitest";
import { SAMPLES } from "@/app/reference/hologram/samples";
import { hologramColors } from "./colors";
import { asRecord, MAX_PARTS, readDesign } from "./design";
import { chosenHologram, readHologram, writeHologram } from "./figure";
import { createMade } from "./made";
import { createUniforms } from "./material";
import type { Figure } from "./shapes";

const ball = { shape: "ball", at: [0, 0, 0], size: [1, 1, 1] };

function made(value: unknown): Figure {
  const design = readDesign(value);
  if (!design) throw new Error("not a design");
  return createMade(design, createUniforms(hologramColors("p")));
}
function bounds(figure: Figure) {
  figure.object.updateMatrixWorld(true);
  return new THREE.Box3().setFromObject(figure.object, true);
}
function run(figure: Figure, level: number) {
  for (let i = 0; i < 40; i++) {
    figure.tick({
      time: 1 + i / 60,
      delta: 1 / 60,
      level,
      state: "speaking",
    });
  }
}

describe("a design from outside", () => {
  it("is read back unchanged when it is sound", () => {
    const once = readDesign(SAMPLES.owl);
    expect(once?.parts).toHaveLength(
      (asRecord(SAMPLES.owl).parts as unknown[]).length,
    );
    expect(readDesign(JSON.parse(JSON.stringify(once)))).toEqual(once);
  });

  it("keeps numbers inside the limits and drops parts it cannot draw", () => {
    const design = readDesign({
      name: "x",
      parts: [
        { ...ball, at: [99, -99, 0], size: [900, 0, 1], around: 5000 },
        { ...ball, glow: Number.NaN },
        { ...ball, move: "explode" },
        { shape: "dragon", size: [1, 1, 1] },
        { shape: "lathe", profile: [[1, 0]] },
        { shape: "tube", path: "no" },
        { shape: "box" },
        null,
      ],
    });
    expect(design?.parts).toHaveLength(3);
    expect(design?.parts[0]).toMatchObject({
      at: [1.5, -1.5, 0],
      size: [3, 0.005, 1],
      around: 16,
    });
    expect(design?.parts[1].glow).toBe(1);
    expect(design?.parts[2].move).toBeNull();
  });

  it("is refused when too little is left, and cut when there is too much", () => {
    const parts = [ball, ball, ball];
    for (const value of [
      null,
      [],
      "x",
      { parts },
      { name: " ", parts },
      { name: "x", parts: [ball, ball] },
    ]) {
      expect(readDesign(value)).toBeNull();
    }
    expect(readHologram({ figure: "made" })).toBeNull();
    const many = { name: "x", parts: Array.from({ length: 500 }, () => ball) };
    expect(readDesign(many)?.parts).toHaveLength(MAX_PARTS);
  });
});

describe.each(Object.entries(SAMPLES))("the made %s", (_name, sample) => {
  it("cuts a long name by whole characters, as the server counts them", () => {
    const named = (name: string) =>
      readDesign({ ...asRecord(SAMPLES.owl), name })?.name;
    expect(named("\u{1F680}".repeat(60))).toBe("\u{1F680}".repeat(60));
    expect(named("\u{1F680}".repeat(61))).toBe("\u{1F680}".repeat(60));
  });

  it("is stored with only the fields each shape uses, and reads back", () => {
    const hologram = readHologram({ figure: "made", design: sample });
    const doc = writeHologram({ identity: { name: "x" } }, hologram);
    expect(chosenHologram(doc)).toEqual(hologram);
    // The server refuses these: persona-core, `HologramPart._fields_fit_the_shape`.
    const design = asRecord(asRecord(asRecord(doc.identity).hologram).design);
    for (const part of design.parts as Record<string, unknown>[]) {
      expect("profile" in part).toBe(part.shape === "lathe");
      expect("path" in part).toBe(part.shape === "tube");
      expect("thick" in part).toBe(part.shape === "tube");
      expect(Object.values(part)).not.toContain(null);
    }
  });

  it("fits the picture, whatever size it was written in", () => {
    const box = bounds(made(sample));
    const size = box.getSize(new THREE.Vector3());
    expect(Math.max(size.x, size.y)).toBeGreaterThan(0.8);
    expect(size.x).toBeLessThan(2.5);
    expect(box.max.y).toBeLessThan(1);
    expect(box.min.y).toBeGreaterThan(-1);
  });
});

it("draws the largest design without filling a phone's memory", () => {
  const path = Array.from({ length: 12 }, (_, i) => [i / 10, i % 2, 0.5]);
  const tube = { shape: "tube", path, around: 16, mirror: true };
  for (const move of [undefined, "spin"]) {
    const parts = Array.from({ length: MAX_PARTS }, () => ({ ...tube, move }));
    let corners = 0;
    let meshes = 0;
    made({ name: "x", parts }).object.traverse((o) => {
      if (!(o instanceof THREE.Mesh)) return;
      meshes += 1;
      corners += o.geometry.attributes.position.count;
    });
    expect(corners).toBeLessThan(1_000_000);
    expect(meshes).toBeLessThan(600);
  }
});

it("moves a part that talks along with the voice", () => {
  const talker = {
    name: "x",
    parts: [
      { ...ball, at: [0, -0.5, 0] },
      ball,
      { ...ball, at: [0, 0.5, 0], move: "talk" },
    ],
  };
  const look = (level: number) => {
    const figure = made(talker);
    run(figure, level);
    const seen: string[] = [];
    figure.object.updateMatrixWorld(true);
    figure.object.traverse((o) => {
      seen.push(o.matrixWorld.elements.map((v) => v.toFixed(4)).join());
    });
    return seen.join("|");
  };
  expect(look(0.9)).not.toBe(look(0));
});
