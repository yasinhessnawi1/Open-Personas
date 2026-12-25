import { describe, expect, it } from "vitest";
import { ApiError, readRateLimit } from "./client";
import { readRefusal } from "./refusal";

const refused = (status: number, error: string, detail?: unknown) =>
  new ApiError(status, { error, detail }, readRateLimit(new Headers()));

describe("readRefusal (R9-430)", () => {
  it("gives the API's sentence and the way to billing when the credits are gone", () => {
    expect(
      readRefusal(
        refused(402, "credits_exhausted", "No credits."),
        "Slow down.",
      ),
    ).toEqual({ message: "No credits.", see: "billing" });
  });

  it.each([
    [409, "turn_already_active"],
    [413, "brief_too_long"],
    [429, "concurrency_capped"],
    [429, "daily_spend_cap_exceeded"],
  ])("gives the API's sentence for %i %s", (status, code) => {
    expect(readRefusal(refused(status, code, "Why."), "Slow down.")).toEqual({
      message: "Why.",
    });
  });

  it("uses the caller's words where the API's are technical or missing", () => {
    for (const error of [
      refused(429, "rate_limit_exceeded", "rate limit exceeded"),
      refused(429, "concurrency_capped"),
    ])
      expect(readRefusal(error, "Slow down.")).toEqual({
        message: "Slow down.",
      });
  });

  it("is null for a failure", () => {
    expect(readRefusal(refused(503, "model_unavailable", "x"), "")).toBeNull();
    expect(readRefusal(new TypeError("Failed to fetch"), "")).toBeNull();
  });
});
