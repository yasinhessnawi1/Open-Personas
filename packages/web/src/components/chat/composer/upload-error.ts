/**
 * Why an upload failed, as one sentence for the person: what is wrong with the file, and what
 * to do next. The sentences are in the catalogue, under `chat.composer.validation`, beside the
 * refusals the browser makes itself (`validation-toast.ts`).
 */

import type { useTranslations } from "next-intl";
import { ApiError } from "@/lib/api/client";
import { MAX_UPLOAD_SIZE_BYTES } from "@/lib/api/limits";
import { formatBytes } from "./attach-state";

/**
 * What the API answers, and the sentence for it: a reason (`context.reason`) says more than
 * the error code, and the code more than the status, so they are looked up in that order.
 *
 * API source: `routes/uploads.py`, and the reasons of `persona/documents/errors.py` and
 * `services/image_service.py`.
 */
const SENTENCE: Record<string, string> = {
  // The size of the file. The proxy in front of the API answers 413 without a code.
  oversize: "oversize",
  413: "oversize",
  // Its format.
  unsupported_media_type: "unsupported_format",
  unsupported_format: "unsupported_format",
  // A document that cannot be read.
  empty_file: "empty_file",
  empty_after_decode: "no_text",
  no_rows: "no_text",
  no_sheets: "no_text",
  scan: "scan",
  encrypted: "password",
  password_or_old_format: "password_or_old_format",
  cell_too_long: "cell_too_long",
  corrupt_document: "damaged",
  // A document that holds more than is read of one.
  document_too_long: "too_long",
  // A picture.
  decompression_bomb: "picture_too_large",
  image_too_large: "picture_too_large",
  image_validation_error: "picture_unreadable",
  // The server.
  missing_dependency: "not_installed",
  parser_busy: "busy",
  parser_unavailable: "busy",
  upload_in_progress: "busy",
  uploads_arriving: "busy",
  index_backlog_full: "waiting_for_index",
  // The connection, and the waits the server asks for.
  upload_too_slow: "too_slow",
  parse_cooldown: "wait_after_slow_file",
  parse_budget_exhausted: "wait_after_many_files",
};

/** How long the server asks to wait, in whole minutes, rounded up. */
function waitMinutes(error: ApiError): number {
  const seconds =
    Number(error.context?.retry_after_seconds) ||
    error.rateLimit.retryAfter ||
    60;
  return Math.max(1, Math.ceil(seconds / 60));
}

/**
 * @param error  What `uploadImage`, `uploadDocument` or `uploadTaskAttachment` threw.
 * @param file   The file the person chose.
 * @param t      Translator of the `chat.composer` namespace.
 */
export function uploadErrorMessage(
  error: unknown,
  file: File,
  t: ReturnType<typeof useTranslations>,
): string {
  const values = {
    filename: file.name,
    limit: formatBytes(MAX_UPLOAD_SIZE_BYTES),
  };
  if (!(error instanceof ApiError)) {
    return t("validation.connection_lost", values);
  }
  const sentence =
    SENTENCE[error.context?.reason ?? ""] ??
    SENTENCE[error.code] ??
    SENTENCE[error.status] ??
    "failed";
  return t(`validation.${sentence}`, {
    ...values,
    minutes: waitMinutes(error),
  });
}
