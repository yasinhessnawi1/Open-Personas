import { readFileSync } from "node:fs";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { hologramColors } from "./colors";
import { PEOPLE } from "./look";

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

const RED = hologramColors("p");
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
  vi.unstubAllGlobals();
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

const PERSON = { figure: "human", look: PEOPLE[0] } as const;
/** Serves the figures' files; `body` answers for body-2.bin. */
function serve(body: (signal?: AbortSignal | null) => Promise<Response>) {
  const asked: string[] = [];
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    asked.push(url);
    if (url.endsWith("body-2.bin")) return body(init?.signal);
    return new Response(new Uint8Array(readFileSync(`public${url}`)));
  });
  return asked;
}
const BODY = "/holograms/body-2.bin";

it("draws a face and half a person apart, and loads nothing for an oak", async () => {
  const asked = serve(
    async () => new Response(new Uint8Array(readFileSync(`public${BODY}`))),
  );
  await hologramStill({ figure: "oak" }, RED, true);
  expect(asked).toEqual([]);
  const face = await hologramStill(PERSON, RED);
  expect(await hologramStill(PERSON, RED, true)).not.toBe(face);
  expect(asked).toContain(BODY);
});

it("draws an oak once for large and small", async () => {
  const large = await hologramStill({ figure: "oak" }, RED, true);
  expect(await hologramStill({ figure: "oak" }, RED)).toBe(large);
});

it("waits for a body that does not come once, not for every picture", async () => {
  const waits: (() => void)[] = [];
  vi.spyOn(AbortSignal, "timeout").mockImplementation((ms) => {
    const stop = new AbortController();
    if (ms === 12_000) waits.push(() => stop.abort(new Error("too slow")));
    return stop.signal;
  });
  const asked = serve(
    (signal) =>
      new Promise((_, reject) => {
        signal?.addEventListener("abort", () => reject(signal.reason));
      }),
  );
  const pictures = PEOPLE.map((look) =>
    hologramStill({ figure: "human", look }, RED, true),
  );
  await vi.waitFor(() => expect(waits).toHaveLength(1));
  waits[0]();
  await Promise.all(pictures);
  expect(asked.filter((url) => url === BODY)).toHaveLength(1);
  // Later it is worth another try.
  vi.setSystemTime(Date.now() + 61_000);
  const again = hologramStill(PERSON, hologramColors("another"), true);
  await vi.waitFor(() => expect(waits).toHaveLength(2));
  waits[1]();
  await again;
});
