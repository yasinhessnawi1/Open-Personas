import type { AgentVisualState } from "@/lib/voice/voice-events";
import { chance } from "../look";
import type { Gesture } from "./pose";

/** How much of the person is in the picture. */
export type Shot = "whole" | "half" | "close" | "beside";
/** `whole`: the persona's page, where it stays in full view. `call`: it comes
 * closer, steps back and walks about by itself. `chat`: it stays in its place
 * beside the conversation and fills a tall, narrow picture. */
export type Role = "whole" | "call" | "chat";

export interface Direction {
  shot: Shot;
  gesture: Gesture;
  /** Metres from the middle of the stage: to the side, and nearer. */
  goal: readonly [x: number, z: number];
}
interface Beat extends Direction {
  /** Seconds. */
  lasts: number;
}

const MIDDLE = [0, 0.1] as const;
const GREETING: Beat = {
  shot: "whole",
  gesture: "wave",
  goal: MIDDLE,
  lasts: 2.8,
};
/** Livelier or calmer than this persona usually speaks. */
const LIVELY = 1.3;
const CALM = 0.75;
/** Seconds of speech before "usually" means something. */
const HEARD_ENOUGH = 4;

/** How loud it is now against how loud it usually is; 1 is as usual. */
function energyMeter() {
  let usual = 0;
  let recent = 0;
  let heard = 0;
  return (level: number, delta: number): number => {
    heard += delta;
    if (heard === 0) return 1; // the first frame can take no time
    // A plain average at first, then one that follows slowly.
    usual += (level - usual) * Math.min(1, delta / Math.min(heard, 30));
    recent += (level - recent) * Math.min(1, delta / 1.5);
    return heard < HEARD_ENOUGH || usual < 0.01 ? 1 : recent / usual;
  };
}

/**
 * Decides what a persona does by itself: a small play of beats for what is going
 * on now. It knows whether the persona listens, thinks or speaks and how lively
 * its voice is; it does not know what is being said.
 */
export function createDirector(
  role: Role,
  seed = 7,
): (frame: {
  time: number;
  delta: number;
  level: number;
  state: AgentVisualState;
}) => Direction {
  const random = chance(seed);
  const between = (from: number, to: number) => from + random() * (to - from);
  const aside = () =>
    [(random() < 0.5 ? -1 : 1) * between(0.25, 0.5), between(-0.3, 0)] as const;
  const energy = energyMeter();
  /** How many beats this state has had. */
  let count = 0;

  const speak = (vigour: number): Beat => {
    const near = { goal: MIDDLE, lasts: between(3.5, 6) };
    if (count === 0) return { ...near, shot: "half", gesture: "explain" };
    if (vigour > LIVELY) return { ...near, shot: "whole", gesture: "open" };
    if (vigour < CALM) return { ...near, shot: "close", gesture: "heart" };
    const usual = [
      { shot: "close", gesture: "none" },
      { shot: "half", gesture: "open" },
      { shot: "half", gesture: "explain" },
      { shot: "whole", gesture: "explain" },
    ] as const;
    return { ...near, ...usual[(count - 1) % usual.length] };
  };
  const think = (): Beat =>
    count === 0
      ? { shot: "half", gesture: "think", goal: MIDDLE, lasts: 4 }
      : // A long thought: it paces up and down.
        { shot: "whole", gesture: "think", goal: aside(), lasts: 3 };
  const listen = (): Beat =>
    count % 2 === 0
      ? {
          shot: "half",
          gesture: "none",
          goal: MIDDLE,
          lasts: between(12, 20),
        }
      : { shot: "whole", gesture: "none", goal: aside(), lasts: 4 };

  const next = (state: AgentVisualState, vigour: number): Beat => {
    const beat =
      state === "speaking"
        ? speak(vigour)
        : state === "thinking"
          ? think()
          : listen();
    count += 1;
    if (role === "chat") return { ...beat, shot: "beside", goal: MIDDLE };
    return role === "whole" ? { ...beat, shot: "whole" } : beat;
  };

  let now: Beat = role === "chat" ? { ...GREETING, shot: "beside" } : GREETING;
  let was: AgentVisualState | null = null;
  let until = 0;
  return ({ time, delta, level, state }) => {
    const vigour = state === "speaking" ? energy(level, delta) : 1;
    if (was === null && state === "listening") {
      until = time + GREETING.lasts;
      was = state;
    } else if (state !== was) {
      // What happens now comes first, also before a wave.
      was = state;
      count = 0;
      until = time;
    }
    if (time >= until) {
      now = next(state, vigour);
      until = time + now.lasts;
    }
    return now;
  };
}
