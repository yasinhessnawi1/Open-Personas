import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PersonaHologram } from "./persona-hologram";

const scene = {
  ready: Promise.resolve(),
  setState: vi.fn(),
  turn: vi.fn(),
  resize: vi.fn(),
  setVisible: vi.fn(),
  dispose: vi.fn(),
};
const createHologram = vi.fn();
vi.mock("@/lib/hologram/scene", () => ({
  createHologram: (...args: unknown[]) => createHologram(...args),
}));

let onView: (entries: { isIntersecting: boolean }[]) => void = () => {};

beforeEach(() => {
  vi.clearAllMocks();
  scene.ready = Promise.resolve();
  createHologram.mockReturnValue(scene);
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    },
  );
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      constructor(callback: typeof onView) {
        onView = callback;
      }
      observe() {}
      disconnect() {}
    },
  );
});
afterEach(() => vi.unstubAllGlobals());

const show = (props: Partial<Parameters<typeof PersonaHologram>[0]> = {}) => (
  <PersonaHologram
    personaId="p1"
    figure="oak"
    label="Hologram of Old Oak"
    fallback={<span>initials</span>}
    {...props}
  />
);

describe("PersonaHologram", () => {
  it("replaces the fallback once the figure is drawn", async () => {
    const { container } = render(show());
    expect(screen.getByText("initials")).toBeInTheDocument();
    await waitFor(() =>
      expect(container.querySelector("canvas")).not.toBeNull(),
    );
    expect(screen.queryByText("initials")).toBeNull();
    expect(
      screen.getByRole("img", { name: "Hologram of Old Oak" }),
    ).toBeInTheDocument();
  });

  it("keeps the fallback when 3D is not available", async () => {
    createHologram.mockImplementation(() => {
      throw new Error("no WebGL");
    });
    const { container } = render(show());
    await waitFor(() => expect(createHologram).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.getByText("initials")).toBeInTheDocument();
    expect(container.querySelector("canvas")).toBeNull();
  });

  it("frees the scene when the figure file does not load", async () => {
    scene.ready = Promise.reject(new Error("404"));
    render(show({ figure: "person" }));
    await waitFor(() => expect(scene.dispose).toHaveBeenCalledOnce());
    expect(screen.getByText("initials")).toBeInTheDocument();
  });

  it("stops drawing off screen and frees the scene when it goes away", async () => {
    const { container, unmount } = render(show());
    await waitFor(() =>
      expect(container.querySelector("canvas")).not.toBeNull(),
    );
    act(() => onView([{ isIntersecting: false }]));
    expect(scene.setVisible).toHaveBeenLastCalledWith(false);
    unmount();
    expect(scene.dispose).toHaveBeenCalledOnce();
  });

  it("passes the state on without starting over", async () => {
    const { rerender } = render(show());
    await waitFor(() => expect(createHologram).toHaveBeenCalled());
    rerender(show({ state: "thinking" }));
    expect(scene.setState).toHaveBeenLastCalledWith("thinking");
    expect(createHologram).toHaveBeenCalledOnce();
  });

  it("asks for a still picture under reduced motion", async () => {
    vi.spyOn(window, "matchMedia").mockReturnValue({
      matches: true,
    } as MediaQueryList);
    render(show());
    await waitFor(() => expect(createHologram).toHaveBeenCalled());
    expect(createHologram.mock.calls[0][1]).toMatchObject({
      figure: "oak",
      still: true,
    });
  });
});
