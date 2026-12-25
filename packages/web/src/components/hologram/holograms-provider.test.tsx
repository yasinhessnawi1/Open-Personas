import { act, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { Hologram } from "@/lib/hologram/figure";
import {
  type Holograms,
  HologramsProvider,
  useHologramOf,
  useShowHologram,
} from "./holograms-provider";

let show: (id: string, hologram: Hologram | null) => void = () => {};
const drawn = vi.fn();
function Probe() {
  show = useShowHologram();
  drawn();
  return <p>{useHologramOf("p1")?.figure ?? "none"}</p>;
}
const app = (loaded: Holograms) => (
  <HologramsProvider loaded={loaded}>
    <Probe />
  </HologramsProvider>
);

it("follows a change at once, and a fresh load after it", () => {
  const { rerender } = render(app({ p1: { figure: "oak" } }));
  expect(screen.getByText("oak")).toBeInTheDocument();
  act(() => show("p1", { figure: "robot" }));
  expect(screen.getByText("robot")).toBeInTheDocument();
  act(() => show("p1", null));
  expect(screen.getByText("none")).toBeInTheDocument();
  rerender(app({ p1: { figure: "star" } }));
  expect(screen.getByText("star")).toBeInTheDocument();
});

it("does not draw every avatar again when the same one is said again", () => {
  render(app({ p1: { figure: "oak" } }));
  act(() => show("p1", { figure: "robot" }));
  drawn.mockClear();
  // React may look once more before it stops; typing must not go on drawing.
  for (let i = 0; i < 10; i++) act(() => show("p1", { figure: "robot" }));
  expect(drawn.mock.calls.length).toBeLessThanOrEqual(1);
});
