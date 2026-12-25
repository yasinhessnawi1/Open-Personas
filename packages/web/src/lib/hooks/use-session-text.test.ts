import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useSessionText } from "./use-session-text";

const textOf = (key: string | null) =>
  renderHook(() => useSessionText(key)).result;

describe("useSessionText (R9-432)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    window.sessionStorage.clear();
  });

  it("has the text again after a reload, until it is emptied", () => {
    const first = textOf("k");
    act(() => first.current[1]("half a sentence"));
    const again = textOf("k");
    expect(again.current[0]).toBe("half a sentence");
    act(() => again.current[1](""));
    expect(window.sessionStorage).toHaveLength(0);
  });

  it("keeps nothing without a key", () => {
    const text = textOf(null);
    act(() => text.current[1]("half a sentence"));
    expect(text.current[0]).toBe("half a sentence");
    expect(window.sessionStorage).toHaveLength(0);
  });

  it("still takes text when the browser refuses to store it", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("full", "QuotaExceededError");
    });
    const text = textOf("k");
    act(() => text.current[1]("half a sentence"));
    expect(text.current[0]).toBe("half a sentence");
  });
});
