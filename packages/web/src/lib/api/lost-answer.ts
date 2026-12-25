import { ApiError } from "./client";

/**
 * Whether a failed request may have been carried out all the same: the connection broke, or
 * a proxy gave up waiting for the API (502, 504). Then "try again" could do it twice.
 */
export function isAnswerLost(error: unknown): boolean {
  if (!(error instanceof ApiError)) return true;
  return error.status === 502 || error.status === 504;
}
