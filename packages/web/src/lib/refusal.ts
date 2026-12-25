import { ApiError } from "@/lib/api/client";

/** Why the API would not do something, in words for the person who asked (R9-430). */
export interface Refusal {
  message: string;
  /** The page that helps, linked beside the words. */
  see?: "billing" | "tasks" | "personas";
}

/** Refusals whose `detail` is written for people. In the others it is a technical
 * phrase such as "rate limit exceeded". */
const WRITTEN_FOR_PEOPLE = new Set([
  "credits_exhausted",
  "daily_spend_cap_exceeded",
  "background_work_unavailable",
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
