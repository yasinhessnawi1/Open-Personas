import { describe, expect, it } from "vitest";
import {
  ApiError,
  type ApiErrorBody,
  readRateLimit,
  unwrap,
} from "@/lib/api/client";
import { readRefusal } from "./refusal";

const refused = (status: number, body: ApiErrorBody) =>
  new ApiError(status, body, readRateLimit(new Headers()));

describe("readRefusal (R9-430)", () => {
  it("gives the API's sentence and the way to billing when the credits are gone", () => {
    const noCredits = refused(402, {
      error: "credits_exhausted",
      detail: "You're out of credits. Add a credit pack to keep going.",
    });
    expect(readRefusal(noCredits, "Too many.")).toEqual({
      message: "You're out of credits. Add a credit pack to keep going.",
      see: "billing",
    });
  });

  it("uses the caller's words for the rate limit, whose detail is technical", () => {
    const tooFast = refused(429, {
      error: "rate_limit_exceeded",
      detail: "rate limit exceeded",
    });
    expect(readRefusal(tooFast, "Too many.")).toEqual({ message: "Too many." });
  });

  it("does not call the daily limit a short wait", () => {
    const capped = refused(429, {
      error: "daily_spend_cap_exceeded",
      detail: "Daily spend cap reached. This resets at UTC midnight.",
    });
    expect(readRefusal(capped, "Too many.")?.message).toBe(
      "Daily spend cap reached. This resets at UTC midnight.",
    );
  });

  it("is null for a failure, so the caller says what did not work", async () => {
    const down = refused(503, {
      error: "model_unavailable",
      detail: "model backend is not configured",
    });
    expect(readRefusal(down, "Too many.")).toBeNull();
    expect(readRefusal(new TypeError("fetch failed"), "Too many.")).toBeNull();
    // An answer that is not our JSON, such as a proxy's error page.
    const page = await unwrap({
      error: "<html>Bad gateway</html>",
      response: new Response(null, { status: 502 }),
    }).catch((e: unknown) => e);
    expect(readRefusal(page, "Too many.")).toBeNull();
  });
});
