import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useMakeHologram } from "./use-make-hologram";

const api = { GET: vi.fn(), POST: vi.fn() };
vi.mock("@/lib/api/use-api", () => ({ useApi: () => api }));

beforeEach(() => {
  vi.useFakeTimers();
  vi.resetAllMocks();
  api.POST.mockResolvedValue({ response: { ok: true, status: 202 } });
});
afterEach(() => vi.useRealTimers());

const status = (hologram_status: string | null, hologram: unknown = null) => ({
  data: { hologram_status, hologram },
});
const wait = (ms: number) =>
  act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
function setup(pending = false) {
  const onMade = vi.fn();
  const hook = renderHook(() =>
    useMakeHologram({ personaId: "p1", pending, onMade }),
  );
  return { onMade, ...hook };
}

describe("useMakeHologram", () => {
  it("asks for one, waits for it and hands it over once", async () => {
    api.GET.mockResolvedValueOnce(status("pending")).mockResolvedValue(
      status(null, { figure: "robot" }),
    );
    const { result, onMade } = setup();
    await act(() => result.current.make());
    expect(result.current.making).toBe(true);
    await wait(3000);
    expect(onMade).not.toHaveBeenCalled();
    await wait(60_000);
    expect(onMade).toHaveBeenCalledExactlyOnceWith({ figure: "robot" });
    expect(result.current).toMatchObject({ making: false, problem: null });
    expect(api.GET).toHaveBeenCalledTimes(2);
  });

  it("waits for the one a new persona is already getting", async () => {
    api.GET.mockResolvedValue(status(null, { figure: "oak" }));
    const { onMade } = setup(true);
    await wait(3000);
    expect(api.POST).not.toHaveBeenCalled();
    expect(onMade).toHaveBeenCalledWith({ figure: "oak" });
  });

  it.each([
    [503, "off"],
    [429, "limit"],
    [500, "failed"],
  ])("says so when the server answers %i", async (code, problem) => {
    api.POST.mockResolvedValue({ response: { ok: false, status: code } });
    const { result } = setup();
    await act(() => result.current.make());
    expect(result.current).toMatchObject({ making: false, problem });
  });

  it("says so when it could not be made, and keeps the old one", async () => {
    api.GET.mockResolvedValue(status("failed", { figure: "star" }));
    const { result, onMade } = setup(true);
    await wait(3000);
    expect(result.current).toMatchObject({ making: false, problem: "failed" });
    expect(onMade).not.toHaveBeenCalled();
  });

  it("goes on after a lost connection and gives up in the end", async () => {
    api.GET.mockRejectedValue(new Error("offline"));
    const { result } = setup(true);
    await wait(60_000);
    expect(result.current.making).toBe(true);
    await wait(300_000);
    expect(result.current).toMatchObject({ making: false, problem: "slow" });
  });

  it("stops asking when the page is left", async () => {
    api.GET.mockResolvedValue(status("pending"));
    const { unmount } = setup(true);
    await wait(3000);
    unmount();
    await wait(30_000);
    expect(api.GET).toHaveBeenCalledOnce();
  });
});
