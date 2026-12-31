import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PersonaHologram } from "./persona-hologram";

const scene = {
  ready: Promise.resolve(),
  setState: vi.fn(),
  feel: vi.fn(),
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
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const show = (props: Partial<Parameters<typeof PersonaHologram>[0]> = {}) => (
  <PersonaHologram
    personaId="p1"
    hologram={{ figure: "oak" }}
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
    render(show({ hologram: { figure: "person" } }));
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

  it("asks for a whole body where one is wanted", async () => {
    const { rerender } = render(show());
    await waitFor(() => expect(createHologram).toHaveBeenCalled());
    expect(createHologram.mock.lastCall?.[1].body).toBeUndefined();
    rerender(show({ body: "call" }));
    await waitFor(() => expect(createHologram).toHaveBeenCalledTimes(2));
    expect(createHologram.mock.lastCall?.[1].body).toBe("call");
  });

  it("asks for a still picture under reduced motion", async () => {
    let onChange = () => {};
    const motion = {
      matches: false,
      addEventListener: (_: string, listener: () => void) => {
        onChange = listener;
      },
      removeEventListener: () => {},
    };
    vi.spyOn(window, "matchMedia").mockReturnValue(
      motion as unknown as MediaQueryList,
    );
    render(show());
    await waitFor(() => expect(createHologram).toHaveBeenCalled());
    expect(createHologram.mock.lastCall?.[1]).toMatchObject({ still: false });
    motion.matches = true;
    act(() => onChange());
    await waitFor(() => expect(createHologram).toHaveBeenCalledTimes(2));
    expect(createHologram.mock.lastCall?.[1]).toMatchObject({
      hologram: { figure: "oak" },
      still: true,
    });
  });

  it("starts once when reduced motion is already on", async () => {
    vi.spyOn(window, "matchMedia").mockReturnValue({
      matches: true,
      addEventListener: () => {},
      removeEventListener: () => {},
    } as unknown as MediaQueryList);
    const { container } = render(show());
    await waitFor(() =>
      expect(container.querySelector("canvas")).not.toBeNull(),
    );
    expect(createHologram).toHaveBeenCalledOnce();
    expect(createHologram.mock.lastCall?.[1]).toMatchObject({ still: true });
  });

  it("leaves no empty box when 3D is not available and there is no fallback", async () => {
    createHologram.mockImplementation(() => {
      throw new Error("no WebGL");
    });
    const { container } = render(show({ fallback: undefined }));
    await waitFor(() =>
      expect(container.querySelector("[data-figure]")).not.toBeVisible(),
    );
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("starts again after a lost graphics connection, but not for ever", async () => {
    const { container } = render(show());
    for (let lost = 1; lost <= 3; lost++) {
      await waitFor(() =>
        expect(container.querySelector("canvas")).not.toBeNull(),
      );
      act(() => {
        container
          .querySelector("canvas")
          ?.dispatchEvent(new Event("webglcontextlost"));
      });
      expect(scene.dispose).toHaveBeenCalledTimes(lost);
    }
    await act(async () => {});
    expect(createHologram).toHaveBeenCalledTimes(3);
    expect(screen.getByText("initials")).toBeInTheDocument();
  });

  it("keeps restarting when the losses are far apart", async () => {
    let now = 0;
    vi.spyOn(performance, "now").mockImplementation(() => now);
    const { container } = render(show());
    for (let lost = 1; lost <= 5; lost++) {
      await waitFor(() =>
        expect(container.querySelector("canvas")).not.toBeNull(),
      );
      now += 60_000;
      act(() => {
        container
          .querySelector("canvas")
          ?.dispatchEvent(new Event("webglcontextlost"));
      });
    }
    await waitFor(() =>
      expect(container.querySelector("canvas")).not.toBeNull(),
    );
    expect(createHologram).toHaveBeenCalledTimes(6);
  });

  it("frees the old figure and shows the new one when it changes", async () => {
    const { container, rerender } = render(show());
    await waitFor(() =>
      expect(container.querySelector("canvas")).not.toBeNull(),
    );
    rerender(show({ hologram: { figure: "robot" } }));
    expect(scene.dispose).toHaveBeenCalledOnce();
    await waitFor(() => expect(createHologram).toHaveBeenCalledTimes(2));
    expect(createHologram.mock.lastCall?.[1]).toMatchObject({
      hologram: { figure: "robot" },
    });
    await waitFor(() =>
      expect(container.querySelectorAll("canvas")).toHaveLength(1),
    );
  });

  it("shows nothing when it goes away before the figure has loaded", async () => {
    let finish = () => {};
    scene.ready = new Promise((resolve) => {
      finish = resolve;
    });
    const { unmount } = render(show({ hologram: { figure: "person" } }));
    await waitFor(() => expect(createHologram).toHaveBeenCalled());
    unmount();
    expect(scene.dispose).toHaveBeenCalledOnce();
    await act(async () => finish());
    expect(document.querySelector("canvas")).toBeNull();
  });
});

it("passes each new feeling on once", async () => {
  const felt = { feeling: "joy" } as const;
  const { rerender } = render(show());
  await waitFor(() => expect(createHologram).toHaveBeenCalled());
  await act(async () => {});
  rerender(show({ felt }));
  rerender(show({ felt, state: "speaking" }));
  expect(scene.feel).toHaveBeenCalledExactlyOnceWith("joy");
  rerender(show({ felt: { ...felt } }));
  expect(scene.feel).toHaveBeenCalledTimes(2);
});

it("feels what came before the figure was there, once it is", async () => {
  let arrive = () => {};
  scene.ready = new Promise<undefined>((done) => {
    arrive = () => done(undefined);
  });
  render(show({ felt: { feeling: "worry" } }));
  await waitFor(() => expect(createHologram).toHaveBeenCalled());
  await act(async () => {});
  expect(scene.feel).not.toHaveBeenCalled();
  await act(async () => arrive());
  expect(scene.feel).toHaveBeenCalledExactlyOnceWith("worry");
});
