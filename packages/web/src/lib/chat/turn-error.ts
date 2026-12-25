/**
 * The terminal `error` frame of a chat turn's stream (Spec P1), read once.
 *
 * The detached worker ends a failed turn with
 * `event: error` / `data: {"error", "message", "user_facing"}`. Most failures
 * carry `turn_failed`. R9-316 / ASK-50 adds `turn_unsaved`: the answer streamed
 * to the user in full and only saving it to the conversation failed. That turn
 * is charged once (the owner's ruling), so the client keeps the streamed text,
 * shows the server's sentence saying the answer was delivered, and offers no
 * retry, because a retry is a new turn and would be charged again.
 */

/** The code of a turn whose answer was delivered but could not be saved. */
export const TURN_UNSAVED = "turn_unsaved";

const TURN_FAILED = "turn_failed";

export interface TurnError {
  /** The frame's `error` code (`turn_failed`, `turn_unsaved`, ...). */
  code: string;
  /** The frame's `message`, when it is a string. */
  message: string | null;
  /** Whether the server marked `message` as safe to show a person. */
  userFacing: boolean;
}

const MALFORMED: TurnError = {
  code: TURN_FAILED,
  message: null,
  userFacing: false,
};

/**
 * Parse an `error` frame's `data`. Never throws: a malformed frame is an
 * ordinary failure, so an unreadable frame can never hide the retry.
 */
export function parseTurnError(data: string): TurnError {
  let value: unknown;
  try {
    value = JSON.parse(data);
  } catch {
    return MALFORMED;
  }
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return MALFORMED;
  }
  const frame = value as Record<string, unknown>;
  return {
    code: typeof frame.error === "string" ? frame.error : TURN_FAILED,
    message: typeof frame.message === "string" ? frame.message : null,
    userFacing: frame.user_facing === true,
  };
}

/** Whether the failed turn's answer was delivered (and charged once). */
export function isAnswerDelivered(turnError: TurnError | null): boolean {
  return turnError?.code === TURN_UNSAVED;
}

/**
 * Whether the tail reply may offer "Retry". Not after a delivered answer: the
 * user has it, and a retry would run (and charge) a new turn.
 */
export function turnRetryAllowed(turnError: TurnError | null): boolean {
  return !isAnswerDelivered(turnError);
}

/**
 * R9-333: the `kind` of the entry that ends a saved reply's log with the turn's
 * outcome (`{kind: "turn_outcome", code}`, mirrored from the API's
 * `chat_turn_worker.turn_outcome_entry`). The live `error` frame reaches only a
 * client that is still listening, so a delivered-but-unsaved turn also saves
 * the frame's code on its reply, where a refresh or a reattach reads it.
 */
export const TURN_OUTCOME_KIND = "turn_outcome";

/** The outcome code a saved reply's log ends with, when it carries one. */
export function persistedTurnOutcome(
  events: readonly Record<string, unknown>[],
): string | undefined {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const entry = events[i];
    if (entry.kind === TURN_OUTCOME_KIND) {
      return typeof entry.code === "string" ? entry.code : undefined;
    }
  }
  return undefined;
}

interface SavedTurnLike {
  role: string;
  turnOutcome?: string;
  streamingStatus?: string;
  unsent?: unknown;
}

/**
 * Whether the conversation's saved tail reply is a turn that finished cleanly
 * (R9-333 review). A reconcile after a dropped stream uses it to clear the
 * failure it assumed when the stream broke: the answer is all there, and a
 * Retry would run (and charge) the turn again.
 */
export function savedTurnEndedCleanly(
  messages: readonly SavedTurnLike[],
): boolean {
  const tail = messages.at(-1);
  return tail?.role === "assistant" && tail.streamingStatus === "complete";
}

/**
 * The failure a conversation's saved tail reply still has to show (R9-333):
 * a delivered-but-unsaved answer read back after a refresh, or after a dropped
 * stream's reconcile, as if its `turn_unsaved` frame had arrived. The server's
 * sentence is not saved, so the notice shows its own copy. Only the tail reply
 * counts (it is the one that would carry the Retry), also with an unsent message
 * under it (R9-429); `null` otherwise.
 */
export function savedTurnError(
  messages: readonly SavedTurnLike[],
): TurnError | null {
  const tail = messages.filter((m) => !m.unsent).at(-1);
  if (tail?.role !== "assistant" || tail.turnOutcome !== TURN_UNSAVED) {
    return null;
  }
  return { code: TURN_UNSAVED, message: null, userFacing: false };
}
