import { describe, expect, it } from "vitest";
import type { ChatMessageView } from "@/components/chat/message-element";
import {
  isAnswerDelivered,
  parseTurnError,
  savedTurnEndedCleanly,
  savedTurnError,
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
  "The answer above was delivered, but it could not be saved to this conversation, so there is no need to send it again.";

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

/**
 * R9-333: a client that missed the live frame (a page refresh, or a reattach
 * after the stream dropped just before it) reads the turn's outcome from the
 * saved reply instead. Only the conversation's tail reply counts: it is the one
 * that would carry the Retry.
 */
describe("savedTurnError", () => {
  const user: ChatMessageView = { id: "u1", role: "user", content: "hello" };
  const delivered: ChatMessageView = {
    id: "m1",
    role: "assistant",
    content: "the whole answer",
    turnOutcome: TURN_UNSAVED,
  };
  const conversation = (...messages: ChatMessageView[]) => messages;

  it("reads a delivered-but-unsaved tail reply", () => {
    const err = savedTurnError(conversation(user, delivered));
    expect(err).toEqual({
      code: TURN_UNSAVED,
      message: null,
      userFacing: false,
    });
    expect(isAnswerDelivered(err)).toBe(true);
    expect(turnRetryAllowed(err)).toBe(false);
  });

  it("is null for an ordinary tail reply", () => {
    const reply: ChatMessageView = {
      id: "m1",
      role: "assistant",
      content: "ok",
    };
    expect(savedTurnError(conversation(user, reply))).toBeNull();
  });

  it("still reads it with an unsent message under it (R9-429)", () => {
    const unsent = {};
    const words: ChatMessageView = { ...user, id: "own-1", unsent };
    const empty: ChatMessageView = { ...delivered, id: "own-2", unsent };
    empty.turnOutcome = undefined;
    const shown = conversation(user, delivered, words, empty);
    expect(savedTurnError(shown)?.code).toBe(TURN_UNSAVED);
  });

  it("is null once a newer turn follows the delivered reply", () => {
    const next: ChatMessageView = { id: "u2", role: "user", content: "next" };
    const reply: ChatMessageView = { id: "m2", role: "assistant", content: "" };
    expect(
      savedTurnError(conversation(user, delivered, next, reply)),
    ).toBeNull();
  });

  it("is null for an outcome it does not know, and for no messages", () => {
    const other: ChatMessageView = { ...delivered, turnOutcome: "other" };
    expect(savedTurnError(conversation(user, other))).toBeNull();
    expect(savedTurnError(conversation())).toBeNull();
  });
});

describe("savedTurnEndedCleanly", () => {
  const user: ChatMessageView = { id: "u1", role: "user", content: "hello" };
  const reply = (streamingStatus?: string): ChatMessageView => ({
    id: "m1",
    role: "assistant",
    content: "the whole answer",
    streamingStatus,
  });

  it("is true for a tail reply that completed", () => {
    expect(savedTurnEndedCleanly([user, reply("complete")])).toBe(true);
  });

  it("is false for a failed, unknown or missing tail reply", () => {
    expect(savedTurnEndedCleanly([user, reply("error")])).toBe(false);
    expect(savedTurnEndedCleanly([user, reply()])).toBe(false);
    expect(savedTurnEndedCleanly([user])).toBe(false);
    expect(savedTurnEndedCleanly([])).toBe(false);
  });
});
