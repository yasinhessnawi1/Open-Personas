import { afterEach, beforeEach, expect, it, vi } from "vitest";

const gl = {
  made: 0,
  lost: vi.fn(),
  dispose: vi.fn(),
  toBlob: (done: (blob: Blob | null) => void) => done(new Blob(["x"])),
};
vi.mock("three", async (original) => ({
  ...(await original<typeof import("three")>()),
  WebGLRenderer: class {
    domElement = {
      toBlob: (done: (b: Blob | null) => void) => gl.toBlob(done),
    };
    constructor() {
      gl.made += 1;
    }
    setSize() {}
    render() {}
    getContext() {
      return { isContextLost: () => false };
    }
    dispose = gl.dispose;
    forceContextLoss = gl.lost;
  },
}));

const RED: [number, number, number] = [1, 0, 0];
let hologramStill: typeof import("./still").hologramStill;

beforeEach(async () => {
  vi.useFakeTimers();
  vi.resetModules();
  vi.clearAllMocks();
  gl.made = 0;
  let n = 0;
  vi.spyOn(URL, "createObjectURL").mockImplementation(() => `blob:${n++}`);
  ({ hologramStill } = await import("./still"));
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("draws each picture once, all with one 3D context, and then lets it go", async () => {
  const [oak, again, star] = await Promise.all([
    hologramStill({ figure: "oak" }, RED),
    hologramStill({ figure: "oak" }, RED),
    hologramStill({ figure: "star" }, RED),
  ]);
  expect(again).toBe(oak);
  expect(star).not.toBe(oak);
  expect(gl.made).toBe(1);
  expect(gl.lost).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(10_000);
  expect(gl.lost).toHaveBeenCalledOnce();
});

it("goes on with the next picture after one failed, and tries that one again", async () => {
  vi.spyOn(gl, "toBlob").mockImplementationOnce((done) => done(null));
  const first = hologramStill({ figure: "oak" }, RED);
  const next = hologramStill({ figure: "star" }, RED);
  await expect(first).rejects.toThrow("no picture");
  await expect(next).resolves.toMatch(/^blob:/);
  await expect(hologramStill({ figure: "oak" }, RED)).resolves.toMatch(
    /^blob:/,
  );
});
