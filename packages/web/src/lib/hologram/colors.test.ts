import { expect, it } from "vitest";
import { hologramColors } from "./colors";

const IDS = Array.from({ length: 200 }, (_, i) => `persona_${i}`);
/** How bright it looks, 0 to 1; what is written is sRGB. */
function brightness([r, g, b]: readonly [number, number, number]): number {
  const line = (v: number) =>
    v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  return 0.2126 * line(r) + 0.7152 * line(g) + 0.0722 * line(b);
}

it("is about as bright for every persona, violet or green", () => {
  for (const tone of ["skin", "hair", "cloth"] as const) {
    const all = IDS.map((id) => brightness(hologramColors(id)[tone].tint));
    expect(Math.max(...all) / Math.min(...all)).toBeLessThan(1.8);
  }
});

it("sets a face apart from the clothes under it", () => {
  for (const id of IDS) {
    const { skin, cloth } = hologramColors(id);
    expect(brightness(skin.tint)).toBeGreaterThan(brightness(cloth.tint) * 1.5);
  }
});

it("is the same on every visit, and has many more looks than colours", () => {
  expect(hologramColors("persona_1")).toEqual(hologramColors("persona_1"));
  const looks = new Set(IDS.map((id) => JSON.stringify(hologramColors(id))));
  expect(looks.size).toBeGreaterThan(40);
});
