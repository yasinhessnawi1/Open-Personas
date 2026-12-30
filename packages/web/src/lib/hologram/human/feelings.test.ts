import { expect, it } from "vitest";
import { CALM, FEELINGS, Mood } from "./feelings";

const FRAME = 1 / 30;
function live(mood: Mood, seconds: number) {
  for (let t = 0; t < seconds; t += FRAME) mood.tick(FRAME);
}

it.each(FEELINGS)("%s comes quickly, stays, and fades to calm", (feeling) => {
  const mood = new Mood();
  mood.feel(feeling);
  live(mood, 1);
  expect(mood.strength).toBeGreaterThan(0.95);
  live(mood, 3.5);
  expect(mood.strength).toBeGreaterThan(0.95);
  expect(mood.bearing).not.toEqual(CALM);
  live(mood, 8);
  expect(mood.strength).toBeLessThan(0.01);
  for (const value of mood.face.values()) {
    expect(Math.abs(value)).toBeLessThan(0.01);
  }
  for (const [key, value] of Object.entries(CALM)) {
    expect(mood.bearing[key as keyof typeof CALM]).toBeCloseTo(value, 1);
  }
});

it("moves from one feeling to the next without a jump", () => {
  const mood = new Mood();
  mood.feel("joy");
  live(mood, 2);
  const smile = mood.face.get("smile") ?? 0;
  expect(smile).toBeGreaterThan(1.5);
  mood.feel("sadness");
  let before = smile;
  for (let i = 0; i < 60; i++) {
    mood.tick(FRAME);
    const now = mood.face.get("smile") ?? 0;
    expect(before - now).toBeLessThan(smile * 0.2);
    before = now;
  }
  expect(before).toBeLessThan(0.1);
  expect(mood.face.get("frown")).toBeGreaterThan(1.5);
});

it("starts over when the same feeling comes again", () => {
  const mood = new Mood();
  mood.feel("care");
  live(mood, 8);
  const fading = mood.strength;
  mood.feel("care");
  live(mood, 1);
  expect(mood.strength).toBeGreaterThan(fading + 0.3);
});

it("is calm without a feeling, and keeps ordinary time", () => {
  const mood = new Mood();
  live(mood, 3);
  expect(mood.strength).toBe(0);
  expect(mood.face.size).toBe(0);
  expect(mood.bearing).toEqual(CALM);
  expect(mood.clock).toBeCloseTo(3, 1);
});
