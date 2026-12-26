/**
 * Spec HG0: from the sound of a voice to the shape of a mouth, on this device.
 *
 * Louder speech is a more open mouth, and the balance of high and low sound says
 * whether the lips are wide ("ee") or round ("oo"). That is all, on purpose: the
 * numbers were settled against recordings with the exact moment of every mouth
 * position. This followed the opening better, and with no delay, than a library
 * that guesses single speech sounds (docs, HG0 section 13).
 */
export interface Mouth {
  /** 0 shut, 1 wide open. */
  open: number;
  /** -1 round, 1 wide. */
  wide: number;
}

export const SHUT: Mouth = { open: 0, wide: 0 };

/** In Hz: all of speech, then the parts that tell its vowels apart. */
const BANDS: readonly [number, number][] = [
  [100, 3500],
  [200, 500],
  [500, 900],
  [900, 1500],
  [1500, 2300],
  [2300, 3500],
];
/** How far below its loudest a voice still opens the mouth, in tens of dB. */
const RANGE = 2.6;
/** A voice is never taken to be quieter than this, so noise stays shut. */
const QUIETEST = -4.5;
/** How fast a louder moment is forgotten, in tens of dB a second. */
const FORGET = 0.2;

const clamp = (value: number, low: number, high: number) =>
  Math.min(high, Math.max(low, value));

/** The mouth for one moment: the loudness of each band, and of the voice at its
 * loudest lately, as powers of ten. */
export function mouthOf(bands: readonly number[], loudest: number): Mouth {
  const [all, low, vowel, middle, bright, brightest] = bands;
  const loud = clamp((all - loudest) / RANGE + 1, 0, 1) ** 1.6;
  if (loud === 0) return SHUT;
  const openVowel = clamp((vowel - low) * 0.5 + 0.9, 0, 1.2);
  const wide =
    0.69 -
    0.1 * clamp(middle - loudest, -4, 0) +
    0.15 * clamp(bright - loudest, -4, 0) +
    0.19 * clamp(brightest - loudest, -4, 0);
  return {
    open: clamp(loud * (0.55 + 0.6 * openVowel), 0, 1),
    wide: clamp(wide * 1.6, -1, 1) * Math.min(1, loud * 4),
  };
}

/** Reads the mouth from a playing sound. Call it once a frame. The analyser needs
 * a short window without smoothing ({@link MOUTH_ANALYSER}), or it lags. */
export const MOUTH_ANALYSER = { fftSize: 1024, smoothingTimeConstant: 0 };

export function mouthReader(
  analyser: AnalyserNode,
  now: () => number = () => performance.now(),
): () => Mouth {
  const levels = new Float32Array(analyser.frequencyBinCount);
  const width = analyser.context.sampleRate / analyser.fftSize;
  let loudest = -4;
  let last = now();
  return () => {
    analyser.getFloatFrequencyData(levels);
    const bands = BANDS.map(([from, to]) => {
      let power = 0;
      const end = Math.min(levels.length, Math.ceil(to / width));
      for (let i = Math.ceil(from / width); i < end; i++) {
        power += 10 ** (levels[i] / 10);
      }
      return Math.log10(power + 1e-9);
    });
    const time = now();
    const quieter = loudest - ((time - last) / 1000) * FORGET;
    last = time;
    loudest = Math.max(bands[0], quieter, QUIETEST);
    return mouthOf(bands, loudest);
  };
}
