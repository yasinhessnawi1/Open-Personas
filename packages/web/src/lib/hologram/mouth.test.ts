import { expect, it } from "vitest";
import { mouthOf, mouthReader } from "./mouth";

const [LOUD, SILENCE] = [-2, -9];
/** Bands of a voice at its loudest, with the given parts quieter by so much. */
const bands = (...quieter: number[]) => [
  LOUD,
  ...quieter.map((by) => LOUD - by),
];
const AH = bands(0.8, 0, 0.6, 1.4, 1.8);
const EE = bands(0, 1.6, 2.2, 0.7, 0.5);
const OO = bands(0, 0.8, 1.6, 3, 3.6);

it("opens more for ah than for ee, and shuts in silence", () => {
  expect(mouthOf(AH, LOUD).open).toBeGreaterThan(0.9);
  expect(mouthOf(EE, LOUD).open).toBeLessThan(0.75);
  const silence = Array.from({ length: 6 }, () => SILENCE);
  expect(mouthOf(silence, LOUD)).toEqual({ open: 0, wide: 0 });
});

it("is wide for ee and round for oo", () => {
  expect(mouthOf(EE, LOUD).wide).toBeGreaterThan(0.3);
  expect(mouthOf(OO, LOUD).wide).toBeLessThan(-0.1);
});

/** An analyser that hears one tone, `level` in dB. */
function analyser(hears: () => { hertz: number; level: number }) {
  return {
    fftSize: 1024,
    frequencyBinCount: 512,
    context: { sampleRate: 48_000 },
    getFloatFrequencyData(out: Float32Array) {
      const { hertz, level } = hears();
      out.fill(-200);
      out[Math.round(hertz / (48_000 / 1024))] = level;
    },
  } as unknown as AnalyserNode;
}

it("follows a quiet voice as well as a loud one, and ignores faint noise", () => {
  let level = -20;
  let time = 0;
  const read = mouthReader(
    analyser(() => ({ hertz: 700, level })),
    () => time,
  );
  expect(read().open).toBeGreaterThan(0.9);
  level = -38;
  expect(read().open).toBeLessThan(0.4);
  time = 12_000; // the loud part is long ago
  expect(read().open).toBeGreaterThan(0.9);
  level = -75;
  time = 60_000;
  expect(read().open).toBe(0);
});
