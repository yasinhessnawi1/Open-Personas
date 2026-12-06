import { describe, expect, it } from "vitest";
import {
  isAnswerDelivered,
  parseTurnError,
  TURN_UNSAVED,
  turnRetryAllowed,
} from "./turn-error";

/**
 * R9-316 / ASK-50: a chat turn's stream ends with an `error` frame on a
 * server-side failure. When the answer already streamed to the user in full and
 * only saving it failed, the frame carries `turn_unsaved`: the turn was charged
 * once, the text stays on screen, and no retry is offered (a retry is a new turn
 * and would be charged again).
 */

const UNSAVED_MESSAGE =
  "Your answer above was delivered, but it could not be saved to this conversation. You were charged once for it, so there is no need to send it again.";

describe("parseTurnError", () => {
  it("reads the delivered-but-unsaved frame", () => {
    const parsed = parseTurnError(
      JSON.stringify({
        error: TURN_UNSAVED,
        message: UNSAVED_MESSAGE,
        user_facing: true,
      }),
    );
    expect(parsed).toEqual({
      code: "turn_unsaved",
      message: UNSAVED_MESSAGE,
      userFacing: true,
    });
  });

  it("reads the ordinary failure frame unchanged", () => {
    const parsed = parseTurnError(
      JSON.stringify({
        error: "turn_failed",
        message: "boom",
        user_facing: false,
      }),
    );
    expect(parsed).toEqual({
      code: "turn_failed",
      message: "boom",
      userFacing: false,
    });
  });

  it("falls back to a plain failure on a malformed frame", () => {
    expect(parseTurnError("not json")).toEqual({
      code: "turn_failed",
      message: null,
      userFacing: false,
    });
    expect(parseTurnError(JSON.stringify(["x"]))).toEqual({
      code: "turn_failed",
      message: null,
      userFacing: false,
    });
  });

  it("never treats a non-boolean user_facing as showable", () => {
    const parsed = parseTurnError(
      JSON.stringify({ error: "turn_failed", message: 1, user_facing: "true" }),
    );
    expect(parsed).toEqual({
      code: "turn_failed",
      message: null,
      userFacing: false,
    });
  });
});

describe("isAnswerDelivered / turnRetryAllowed", () => {
  it("a delivered-but-unsaved turn offers no retry", () => {
    const err = {
      code: TURN_UNSAVED,
      message: UNSAVED_MESSAGE,
      userFacing: true,
    };
    expect(isAnswerDelivered(err)).toBe(true);
    expect(turnRetryAllowed(err)).toBe(false);
  });

  it("an ordinary failure, or no failure, keeps the retry", () => {
    const failed = { code: "turn_failed", message: null, userFacing: false };
    expect(isAnswerDelivered(failed)).toBe(false);
    expect(turnRetryAllowed(failed)).toBe(true);
    expect(isAnswerDelivered(null)).toBe(false);
    expect(turnRetryAllowed(null)).toBe(true);
  });
});
