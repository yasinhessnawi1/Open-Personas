import { createTranslator } from "next-intl";
import { describe, expect, it } from "vitest";
import messages from "@/i18n/messages/en.json";
import { ApiError, type ApiErrorBody } from "@/lib/api/client";
import { uploadErrorMessage } from "./upload-error";

const t = createTranslator({
  locale: "en",
  messages,
  namespace: "chat.composer",
}) as unknown as Parameters<typeof uploadErrorMessage>[2];

const FILE = new File(["x"], "lease.pdf");
const RATE = { limit: null, remaining: null, reset: null, retryAfter: null };

/** The body of a refusal as `routes/uploads.py` sends it. */
function refusal(
  error: string,
  context?: Record<string, string>,
): ApiErrorBody {
  return { detail: { error, detail: "for the log", context } };
}

describe("uploadErrorMessage", () => {
  it.each<[number, ApiErrorBody | undefined, string]>([
    [413, refusal("upload_too_large"), "over the 20.0 MB upload limit"],
    [413, undefined, "over the 20.0 MB upload limit"], // the proxy: no body
    [415, refusal("unsupported_format"), "isn't a format we can read"],
    [
      422,
      refusal("attachment_validation_error", { reason: "oversize" }),
      "over the 20.0 MB upload limit",
    ],
    [
      422,
      refusal("corrupt_document", { reason: "not_a_zip" }),
      "It may be damaged",
    ],
    [
      422,
      refusal("corrupt_document", { reason: "encrypted" }),
      "Save a copy without one",
    ],
    [
      422,
      refusal("corrupt_document", { reason: "password_or_old_format" }),
      "Save it as docx or xlsx without a password",
    ],
    [
      422,
      refusal("corrupt_document", { reason: "empty_after_decode" }),
      "There is no text in",
    ],
    [
      422,
      refusal("corrupt_document", { reason: "cell_too_long" }),
      "lease.pdf has a cell that is too long to read",
    ],
    [
      422,
      refusal("document_too_long", { reason: "cells" }),
      "Split it into smaller files",
    ],
    [
      422,
      refusal("corrupt_document", { reason: "scan" }),
      "lease.pdf is a scan, so there is no text in it to read. Attach a version with text, or pictures of the pages you need.",
    ],
    [
      422,
      refusal("image_validation_error", { reason: "magic_bytes_mismatch" }),
      "Save it again as PNG or JPEG",
    ],
    [
      422,
      refusal("image_validation_error", { reason: "image_too_large" }),
      "too many pixels",
    ],
    [503, refusal("missing_dependency"), "isn't installed"],
    [
      503,
      refusal("parser_busy", { reason: "wait_expired" }),
      "lease.pdf was not read, because other documents are being read right now. Attach it again in a minute.",
    ],
    [
      429,
      refusal("upload_in_progress"),
      "other documents are being read right now",
    ],
    [
      429,
      refusal("index_backlog_full"),
      "several of your documents are still being indexed",
    ],
    [
      429,
      refusal("parse_cooldown", {
        reason: "parse_cooldown",
        retry_after_seconds: "42",
      }),
      "lease.pdf was not read, because one of your files took too long to read just now. Attach it again in 1 minute.",
    ],
    [
      429,
      refusal("parse_budget_exhausted", {
        reason: "parse_budget_exhausted",
        retry_after_seconds: "541",
      }),
      "Attach it again in 10 minutes.",
    ],
    [
      408,
      refusal("upload_too_slow", { max_seconds: "60" }),
      "The connection was too slow to upload lease.pdf in time. Attach a smaller file, or try again on a faster connection.",
    ],
    [500, { error: "internal_error" }, "couldn't be uploaded"],
  ])("says what a %i means: %j", (status, body, sentence) => {
    const message = uploadErrorMessage(
      new ApiError(status, body, RATE),
      FILE,
      t,
    );

    expect(message).toContain(sentence);
    expect(message).not.toContain("for the log");
  });

  it.each([
    ["the header when the body names no wait", 150, "in 3 minutes"],
    ["a minute when neither names one", null, "in 1 minute."],
  ])("takes the wait from %s", (_name, retryAfter, sentence) => {
    const error = new ApiError(429, refusal("parse_budget_exhausted"), {
      ...RATE,
      retryAfter,
    });
    expect(uploadErrorMessage(error, FILE, t)).toContain(sentence);
  });

  it("says that the connection was lost when there was no answer", () => {
    expect(
      uploadErrorMessage(new Error("upload network failure"), FILE, t),
    ).toContain("The connection was lost before lease.pdf was uploaded");
  });
});
