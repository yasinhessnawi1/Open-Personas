import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
});

describe("the Stop switch (TC0)", () => {
  it.each([
    [undefined, false],
    ["", false],
    ["false", false],
    ["1", false],
    ["true", true],
  ])("NEXT_PUBLIC_CHAT_STOP_ENABLED=%s is %s", async (value, on) => {
    vi.stubEnv("NEXT_PUBLIC_CHAT_STOP_ENABLED", value);
    expect((await import("./stop-switch")).CHAT_STOP_ENABLED).toBe(on);
  });
});
