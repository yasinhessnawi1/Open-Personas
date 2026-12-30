/**
 * Spec HG0, section 15: what a feeling does to the face, the posture and the
 * eyes of a person. It comes quickly, stays a moment and fades to their own calm.
 */
export const FEELINGS = [
  "joy",
  "warmth",
  "pride",
  "curiosity",
  "care",
  "worry",
  "sadness",
  "surprise",
  "thoughtful",
] as const;
export type Feeling = (typeof FEELINGS)[number];

/** How somebody holds themselves. Angles are in radians. */
export interface Bearing {
  /** The upper body: forward, and to the side. */
  lean: number;
  tilt: number;
  /** The head: down, and to the side. */
  nod: number;
  side: number;
  /** Shoulders and chest: 1 open, -1 closed. */
  open: number;
  /** Shoulders up, in metres. */
  lift: number;
  /** How quickly they breathe, blink and sway; 1 is calm. */
  tempo: number;
  /** The eyes: how far they are cast down, and how often they look away. */
  down: number;
  away: number;
}

/** Shapes of the face. `lids` closes both eyes a little. */
type Face = Record<string, number>;
interface Showing extends Partial<Bearing> {
  face: Face;
}

export const CALM: Readonly<Bearing> = {
  lean: 0,
  tilt: 0,
  nod: 0,
  side: 0,
  open: 0,
  lift: 0,
  tempo: 1,
  down: 0,
  away: 1,
};
const KEYS = Object.keys(CALM) as (keyof Bearing)[];

const SHOWN: Record<Feeling, Showing> = {
  joy: {
    face: { smile: 1.9, wide: 0.35, jaw: 0.14, squint: 0.65, brow: 0.35 },
    lean: -0.03,
    nod: -0.06,
    side: 0.03,
    open: 0.8,
    lift: 0.004,
    tempo: 1.35,
    away: 0.5,
  },
  warmth: {
    face: { smile: 1.45, squint: 0.65, sad: 0.2 },
    lean: 0.05,
    nod: 0.03,
    side: 0.1,
    open: 0.35,
    tempo: 0.9,
    away: 0.4,
  },
  pride: {
    face: { smile: 1.15, squint: 0.4, brow: 0.2, press: 0.4 },
    lean: -0.05,
    nod: -0.1,
    open: 1.1,
    lift: 0.003,
    away: 0.5,
  },
  curiosity: {
    face: { smile: 0.5, brow: 1.1, wideEyes: 0.5 },
    lean: 0.09,
    nod: 0.02,
    side: -0.13,
    open: 0.1,
    tempo: 1.1,
    away: 0.2,
  },
  care: {
    face: { smile: 0.4, sad: 1.15, squint: 0.25 },
    lean: 0.07,
    nod: 0.05,
    side: 0.1,
    open: 0.1,
    tempo: 0.8,
    away: 0.2,
  },
  worry: {
    face: { sad: 1.5, knit: 0.7, wideEyes: 0.35, frown: 1, press: 0.6 },
    lean: 0.03,
    nod: 0.03,
    side: -0.03,
    open: -0.6,
    lift: 0.012,
    tempo: 1.25,
    away: 1.6,
  },
  sadness: {
    face: { sad: 1.7, frown: 1.7, press: 0.3, lids: 0.1 },
    lean: 0.08,
    nod: 0.1,
    side: 0.05,
    open: -0.9,
    lift: -0.006,
    tempo: 0.6,
    down: 0.2,
    away: 1.6,
  },
  surprise: {
    face: { brow: 1.5, wideEyes: 0.9, jaw: 0.26, round: 0.2 },
    lean: -0.06,
    nod: -0.05,
    open: 0.3,
    lift: 0.012,
    tempo: 1.4,
    away: 0,
  },
  thoughtful: {
    face: { smile: 0.15, knit: 0.65, brow: 0.25, squint: 0.4, press: 0.6 },
    lean: 0.02,
    nod: 0.03,
    side: 0.08,
    open: -0.1,
    tempo: 0.8,
    away: 2.4,
  },
};

/** Seconds a feeling stays, and then takes to fade. */
const HOLD_S = 5;
const FADE_S = 4;
/** The share of the way a face and a body go in a second. A surprise is quick,
 * and sadness comes slowly. */
const USUAL = { face: 7, body: 2.6 };
const PACE: Partial<Record<Feeling, typeof USUAL>> = {
  surprise: { face: 14, body: 7 },
  sadness: { face: 4, body: 2.6 },
};

/** What a person feels now, moving from one feeling to the next without a jump. */
export class Mood {
  /** 0 their own calm face, 1 the whole feeling. */
  strength = 0;
  /** What the feeling adds to each shape of the face. */
  readonly face = new Map<string, number>();
  readonly bearing: Bearing = { ...CALM };
  /** Seconds as this person lives them: more when excited, fewer when sad. */
  clock = 0;
  private feeling: Feeling | null = null;
  private since = 0;

  feel(feeling: Feeling): void {
    this.feeling = feeling;
    this.since = 0;
  }

  tick(delta: number): void {
    this.since += delta;
    if (this.since > HOLD_S + FADE_S) this.feeling = null;
    const feeling = this.feeling;
    const { bearing } = this;
    const left = Math.min(1, 1 - (this.since - HOLD_S) / FADE_S);
    const share = feeling ? left * left * (3 - 2 * left) : 0;
    const goal: Showing = feeling ? SHOWN[feeling] : { face: {} };
    const pace = (feeling && PACE[feeling]) ?? USUAL;
    const face = Math.min(1, delta * pace.face);
    const body = Math.min(1, delta * pace.body);
    this.strength += (share - this.strength) * face;
    const shapes = new Set([...this.face.keys(), ...Object.keys(goal.face)]);
    for (const shape of shapes) {
      const from = this.face.get(shape) ?? 0;
      const to = (goal.face[shape] ?? 0) * share;
      this.face.set(shape, from + (to - from) * face);
    }
    for (const key of KEYS) {
      const to = CALM[key] + ((goal[key] ?? CALM[key]) - CALM[key]) * share;
      bearing[key] += (to - bearing[key]) * body;
    }
    this.clock += delta * bearing.tempo;
  }
}
