/**
 * Spec HG0: a figure made for one persona, written down as simple parts.
 *
 * The parts come from a language model that read the persona's identity, and from
 * YAML a person can edit, so nothing here is trusted: numbers are clamped, parts
 * that make no sense are left out, and a design with too little left is none.
 * The same limits are in `HologramDesign` in persona-core.
 */
export const PART_SHAPES = [
  "ball",
  "box",
  "cylinder",
  "cone",
  "ring",
  "lathe",
  "tube",
] as const;
export type PartShape = (typeof PART_SHAPES)[number];

export const PART_MOVES = [
  "spin",
  "sway",
  "bob",
  "flap",
  "pulse",
  "talk",
] as const;
export type PartMove = (typeof PART_MOVES)[number];

export type Vector = [x: number, y: number, z: number];

export interface DesignPart {
  shape: PartShape;
  /** Centre of the part; for `lathe` and `tube`, where their own zero goes. */
  at: Vector;
  /** Full width, height and depth. */
  size: Vector;
  /** Degrees around x, y and z. */
  turn: Vector;
  /** `lathe`: radius and height, from bottom to top. */
  profile: [radius: number, y: number][];
  /** `tube`: the points it runs through, and its radius. */
  path: Vector[];
  thick: number;
  glow: number;
  /** Also drawn on the other side, left to right. */
  mirror: boolean;
  /** How many times the part is repeated around the middle. */
  around: number;
  move: PartMove | null;
}

export interface HologramDesign {
  /** What it is, in a few words: "an old lighthouse". */
  name: string;
  parts: DesignPart[];
}

export const MAX_PARTS = 40;
const MIN_PARTS = 3;
const REACH = 1.5;

export function asRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function number(value: unknown, low: number, high: number, otherwise: number) {
  return typeof value === "number" && Number.isFinite(value)
    ? Math.min(high, Math.max(low, value))
    : otherwise;
}

function numbers(
  value: unknown,
  count: number,
  low: number,
  high: number,
): number[] | null {
  if (!Array.isArray(value) || value.length !== count) return null;
  if (!value.every((v) => typeof v === "number" && Number.isFinite(v))) {
    return null;
  }
  return value.map((v: number) => Math.min(high, Math.max(low, v)));
}

function list(value: unknown, most: number): unknown[] {
  return Array.isArray(value) ? value.slice(0, most) : [];
}

function readPart(value: unknown): DesignPart | null {
  const raw = asRecord(value);
  const shape = PART_SHAPES.find((id) => id === raw.shape);
  if (!shape) return null;
  const size = numbers(raw.size, 3, 0.005, 2 * REACH) as Vector | null;
  const profile = list(raw.profile, 16)
    .map((point) => numbers(point, 2, -REACH, REACH))
    .filter((point) => point !== null)
    .map(([radius, y]): [number, number] => [Math.max(0, radius), y]);
  const path = list(raw.path, 12)
    .map((point) => numbers(point, 3, -REACH, REACH) as Vector | null)
    .filter((point) => point !== null);
  if (shape === "lathe" ? profile.length < 2 : false) return null;
  if (shape === "tube" ? path.length < 2 : false) return null;
  if (shape !== "lathe" && shape !== "tube" && !size) return null;
  return {
    shape,
    at: (numbers(raw.at, 3, -REACH, REACH) as Vector | null) ?? [0, 0, 0],
    size: size ?? [1, 1, 1],
    turn: (numbers(raw.turn, 3, -360, 360) as Vector | null) ?? [0, 0, 0],
    profile,
    path,
    thick: number(raw.thick, 0.004, 0.4, 0.02),
    glow: number(raw.glow, 0.3, 2.6, 1),
    mirror: raw.mirror === true,
    around: Math.round(number(raw.around, 1, 16, 1)),
    move: PART_MOVES.find((id) => id === raw.move) ?? null,
  };
}

/** The design a record holds, made safe to draw, or `null` when it holds none. */
export function readDesign(value: unknown): HologramDesign | null {
  const raw = asRecord(value);
  const parts = list(raw.parts, MAX_PARTS)
    .map(readPart)
    .filter((part) => part !== null);
  // Counted in whole characters like the server, so an emoji is never cut in half.
  const name =
    typeof raw.name === "string"
      ? Array.from(raw.name.trim()).slice(0, 60).join("")
      : "";
  if (!name || parts.length < MIN_PARTS) return null;
  return { name, parts };
}

/** The design as a persona's record keeps it: only what each part uses, because
 * the server refuses a field that does not belong to the shape. */
export function storedDesign({ name, parts }: HologramDesign) {
  return {
    name,
    parts: parts.map((part) => ({
      shape: part.shape,
      at: part.at,
      ...(part.shape === "lathe" ? { profile: part.profile } : {}),
      ...(part.shape === "tube" ? { path: part.path, thick: part.thick } : {}),
      ...(part.shape !== "lathe" && part.shape !== "tube"
        ? { size: part.size }
        : {}),
      ...(part.turn.some((degrees) => degrees !== 0)
        ? { turn: part.turn }
        : {}),
      ...(part.glow !== 1 ? { glow: part.glow } : {}),
      ...(part.mirror ? { mirror: true } : {}),
      ...(part.around > 1 ? { around: part.around } : {}),
      ...(part.move ? { move: part.move } : {}),
    })),
  };
}
