"use server";

import { redirect, unstable_rethrow } from "next/navigation";
import { getTranslations } from "next-intl/server";
import type { Notice } from "@/components/patterns/refusal-text";
import { ApiError, unwrap } from "@/lib/api";
import { isAnswerLost } from "@/lib/api/lost-answer";
import { readRefusal } from "@/lib/api/refusal";
import { serverApi } from "@/lib/api/server";

/** One attached file as the hand-off dialog posts it (issue #16). */
interface AttachmentField {
  ref: string;
  filename: string;
  media_type: string;
}

/**
 * Read the dialog's hidden `attachments` field back into typed refs.
 *
 * The field is a JSON array of workspace refs the uploads endpoint already returned, so a
 * malformed or truncated value means the form is not one we wrote: drop it and dispatch
 * the task anyway rather than losing the goal the person typed.
 */
function readAttachments(raw: FormDataEntryValue | null): AttachmentField[] {
  if (typeof raw !== "string" || raw.trim() === "") return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.flatMap((entry) => {
      if (typeof entry !== "object" || entry === null) return [];
      const { ref, filename, media_type } = entry as Record<string, unknown>;
      if (typeof ref !== "string" || ref === "") return [];
      return [
        {
          ref,
          filename: typeof filename === "string" ? filename : "",
          media_type: typeof media_type === "string" ? media_type : "",
        },
      ];
    });
  } catch {
    return [];
  }
}

/**
 * Spec 35 — Tasks-page dispatch. Unlike the per-persona `startRun` (bound to a
 * single persona), this reads BOTH the chosen persona and the task from the
 * form, dispatches the agentic run, and jumps to the run viewer.
 *
 * Issue #16: it also carries the files the person attached to the description, so the
 * persona opens them on its first leg instead of working from the sentence alone.
 *
 * R9-363, R9-430: when no task was started (no worker is running, no credits left, too
 * many at once, the API not reachable) that is returned in words and never thrown, so
 * the dialog shows it and keeps what the person typed.
 */
export async function startTask(
  formData: FormData,
): Promise<Notice | undefined> {
  const personaId = String(formData.get("persona_id") ?? "").trim();
  const task = String(formData.get("task") ?? "").trim();
  if (!personaId || !task) return; // the form disables submit on empty input.
  const attachments = readAttachments(formData.get("attachments"));
  const api = await serverApi();
  let taskId: string;
  try {
    const dispatched = await unwrap(
      await api.POST("/v1/personas/{persona_id}/runs", {
        params: { path: { persona_id: personaId } },
        body: { task, attachments },
      }),
    );
    taskId = dispatched.task_id;
  } catch (e) {
    unstable_rethrow(e); // an erased account is on its way to the goodbye page
    if (e instanceof ApiError && e.code === "background_work_unavailable") {
      return { message: String(e.detail) }; // written for people (R9-363)
    }
    const t = await getTranslations("tasks");
    const refusal = readRefusal(e, t("dispatchTooMany"));
    if (refusal) return refusal;
    console.error("Could not start a task:", e);
    // Without an answer the task may be there all the same, and a second one costs again.
    return isAnswerLost(e)
      ? { message: t("dispatchUnknown"), see: "tasks" }
      : { message: t("dispatchError") };
  }
  // Spec W1 (D-W1-3): a one-off is an ad hoc task; its detail hosts the run as the worker
  // opens it, so the dialog lands there rather than on a run that does not exist yet.
  redirect(`/activity/tasks/${taskId}`);
}
