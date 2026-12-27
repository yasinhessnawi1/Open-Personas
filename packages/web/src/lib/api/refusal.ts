import { ApiError } from "./client";

/** Why the API would not do something, in words for the person who asked (R9-430). */
export interface Refusal {
  message: string;
  /** The page that helps, linked beside the words. */
  see?: "billing";
}

/** Refusals whose `detail` is written for people. In the others it is a technical
 * phrase such as "rate limit exceeded". */
const WRITTEN_FOR_PEOPLE = new Set([
  "credits_exhausted",
  "daily_spend_cap_exceeded",
  "turn_already_active",
  "concurrency_capped",
  "brief_too_long",
]);

/**
 * What to say about a refused call: the API's own sentence, or `tooMany` for too many
 * requests in a short time. Null when it was no refusal but a failure (no connection,
 * a server error): the caller says what did not work.
 */
export function readRefusal(error: unknown, tooMany: string): Refusal | null {
  if (!(error instanceof ApiError)) return null;
  if (WRITTEN_FOR_PEOPLE.has(error.code) && typeof error.detail === "string") {
    return error.status === 402
      ? { message: error.detail, see: "billing" }
      : { message: error.detail };
  }
  return error.isRateLimited ? { message: tooMany } : null;
}

/** The help line the API puts beside a refused message that may show distress (R9-493). */
export function readHelpLine(error: unknown): string | null {
  return error instanceof ApiError ? (error.context?.help_line ?? null) : null;
}
