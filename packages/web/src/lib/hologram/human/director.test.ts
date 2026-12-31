import { expect, it } from "vitest";
import type { AgentVisualState } from "@/lib/voice/voice-events";
import { createDirector, type Direction, type Role } from "./director";

/** Plays a part and lists each new thing the persona does. */
function played(role: Role) {
  const direct = createDirector(role);
  let time = 0;
  return (state: AgentVisualState, seconds: number, level = 0) => {
    const seen: Direction[] = [];
    for (let t = 0; t < seconds; t += 0.05) {
      time += 0.05;
      const now = direct({ time, delta: 0.05, level, state });
      if (seen.at(-1) !== now) seen.push(now);
    }
    return seen;
  };
}

it("greets from afar, then comes closer to listen", () => {
  const beats = played("call")("listening", 8);
  expect(beats.map(({ shot, gesture }) => [shot, gesture])).toEqual([
    ["whole", "wave"],
    ["half", "none"],
  ]);
});

it("walks about while nothing happens, and comes back", () => {
  const goals = played("call")("listening", 60).map(({ goal }) => goal[0]);
  expect(goals.some((x) => Math.abs(x) >= 0.25)).toBe(true);
  const away = goals.findIndex((x) => x !== 0);
  expect(goals[away + 1]).toBe(0);
});

it("answers at once: thinking and speaking do not wait for a beat to end", () => {
  const play = played("call");
  play("listening", 1);
  expect(play("thinking", 0.1)[0].gesture).toBe("think");
  expect(play("speaking", 0.1, 0.4)[0].gesture).toBe("explain");
});

it("changes how near it is while it speaks", () => {
  const shots = played("call")("speaking", 40, 0.4).map(({ shot }) => shot);
  expect(new Set(shots)).toEqual(new Set(["whole", "half", "close"]));
});

it("opens its arms when it is lively and comes close when it is calm", () => {
  const lively = played("call");
  lively("speaking", 20, 0.2);
  expect(lively("speaking", 8, 0.8)).toContainEqual(
    expect.objectContaining({ shot: "whole", gesture: "open" }),
  );
  const calm = played("call");
  calm("speaking", 20, 0.8);
  expect(calm("speaking", 8, 0.1)).toContainEqual(
    expect.objectContaining({ shot: "close", gesture: "heart" }),
  );
});

it("stays in full view on the persona's page", () => {
  const play = played("whole");
  for (const state of ["listening", "thinking", "speaking"] as const) {
    for (const { shot } of play(state, 40, 0.4)) expect(shot).toBe("whole");
  }
});

it("does not wave when it appears in the middle of an answer", () => {
  expect(played("call")("speaking", 0.1, 0.4)[0].gesture).toBe("explain");
});

it("still hears how lively it is after a frame that took no time", () => {
  const direct = createDirector("call");
  direct({ time: 0, delta: 0, level: 0.2, state: "speaking" });
  const seen = new Set<string>();
  for (let time = 0.05; time < 30; time += 0.05) {
    const level = time < 20 ? 0.2 : 0.8;
    const { shot, gesture } = direct({
      time,
      delta: 0.05,
      level,
      state: "speaking",
    });
    seen.add(`${shot} ${gesture}`);
  }
  expect(seen).toContain("whole open");
});

it("keeps its place and the picture beside a chat", () => {
  const play = played("chat");
  const beats = [
    ...play("listening", 40),
    ...play("thinking", 12),
    ...play("speaking", 20, 0.4),
  ];
  expect(new Set(beats.map(({ shot }) => shot))).toEqual(new Set(["beside"]));
  expect(new Set(beats.map(({ goal }) => goal[0]))).toEqual(new Set([0]));
});
