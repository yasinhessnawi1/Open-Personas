"use server";

import { redirect } from "next/navigation";
import { serverApi } from "@/lib/api/server";
import { docToYaml, readPreferredModel, yamlToDoc } from "@/lib/persona-draft";
import { type RebaseResult, rebasePersona } from "@/lib/persona-rebase";
import type { InlineSaveResult, SaveBase } from "@/lib/persona-save-version";

interface PydanticError {
  msg?: string;
}

function formatDetail(detail: unknown, fallback: string): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    const first = detail[0] as PydanticError;
    if (typeof first.msg === "string") return first.msg;
  }
  return fallback;
}

/**
 * Persist an edited persona YAML (PATCH, re-validated server-side) and redirect
 * to its detail page (T08). Returns a structured error on validation failure so
 * the editor can surface it instead of crashing (redirect only on success).
 *
 * ``avatarUrl`` (a workspace ref from an avatar upload) rides the same PATCH; the
 * API leaves the avatar untouched when it is null/omitted, so an unchanged avatar
 * is preserved.
 */
export async function savePersona(
  personaId: string,
  yaml: string,
  avatarUrl?: string | null,
): Promise<{ error: string } | undefined> {
  const api = await serverApi();
  const res = await api.PATCH("/v1/personas/{persona_id}", {
    params: { path: { persona_id: personaId } },
    body: { yaml, avatar_url: avatarUrl ?? null },
  });
  if (res.error !== undefined) {
    const body = res.error as { error?: string; detail?: unknown };
    return {
      error: formatDetail(body.detail, body.error ?? "save_failed"),
    };
  }
  redirect(`/personas/${personaId}`);
}

/**
 * R11-B6 — the consolidated persona page's AUTOSAVE door: the same PATCH as
 * `savePersona`, WITHOUT the redirect (the user is already on the page; a
 * debounced field edit must never navigate). Returns the structured error for
 * the status bar.
 *
 * R9-359: `base` is the version the editor edits. Its `updatedAt` goes out
 * as `expected_updated_at`, exactly the string the API gave, and the version
 * the save wrote comes back for the next save. A 409 with the code
 * `persona_changed_elsewhere` means the persona changed somewhere else (a tool
 * allowed in chat, a voice picked in the background). The stored version is
 * then fetched and the editor's document rebased onto it (`rebasePersona`).
 * When nothing collides the merged document is saved once more with the fresh
 * stamp. The editor then shows what the save stored. When something collides,
 * or the second save is refused too, it is a conflict, and nothing was written.
 * Any other 409 is a plain error.
 *
 * An API from before R9-359 refuses the unknown `expected_updated_at` with 422
 * (extra fields are forbidden). Then the same save goes once more without it,
 * as before, and the answer says so (`unversioned`) so the page stops sending it.
 *
 * `avatarUrl` is sent only when given: the API keeps the stored avatar when the
 * field is absent, so a save never writes an old avatar over a newer one.
 */
export async function savePersonaInline(
  personaId: string,
  yaml: string,
  avatarUrl?: string | null,
  base?: SaveBase | null,
): Promise<InlineSaveResult> {
  const api = await serverApi();
  const patch = (body: string, expected: string | undefined) =>
    api.PATCH("/v1/personas/{persona_id}", {
      params: { path: { persona_id: personaId } },
      body: {
        yaml: body,
        ...(avatarUrl ? { avatar_url: avatarUrl } : {}),
        ...(expected !== undefined ? { expected_updated_at: expected } : {}),
      },
    });
  type PatchResult = Awaited<ReturnType<typeof patch>>;
  const failure = (res: PatchResult): InlineSaveResult => {
    const body = (res.error ?? {}) as { error?: string; detail?: unknown };
    const error = formatDetail(body.detail, body.error ?? "save_failed");
    return isChangedElsewhere(res) ? { error, conflict: true } : { error };
  };

  const first = await patch(yaml, base?.updatedAt);
  if (base && refusesVersionField(first)) {
    const plain = await patch(yaml, undefined);
    if (plain.error !== undefined || plain.data === undefined) {
      return failure(plain);
    }
    return {
      saved: { yaml: plain.data.yaml, updatedAt: plain.data.updated_at },
      unversioned: true,
    };
  }
  if (first.error === undefined && first.data !== undefined) {
    return {
      saved: { yaml: first.data.yaml, updatedAt: first.data.updated_at },
    };
  }
  if (!base || !isChangedElsewhere(first)) return failure(first);

  const current = await api.GET("/v1/personas/{persona_id}", {
    params: { path: { persona_id: personaId } },
  });
  if (current.data === undefined) return failure(first);
  let rebased: RebaseResult;
  try {
    rebased = rebasePersona(
      yamlToDoc(base.yaml),
      yamlToDoc(yaml),
      yamlToDoc(current.data.yaml),
    );
  } catch {
    return failure(first);
  }
  if (rebased.conflicts.length > 0) return failure(first);

  // One retry only: a second refusal is shown as the conflict, never looped.
  const second = await patch(
    docToYaml(rebased.merged),
    current.data.updated_at,
  );
  if (second.error !== undefined || second.data === undefined) {
    return failure(second);
  }
  return {
    saved: { yaml: second.data.yaml, updatedAt: second.data.updated_at },
  };
}

/** An API from before R9-359: a 422 whose detail names `expected_updated_at`. */
function refusesVersionField(res: {
  error?: unknown;
  response: Response;
}): boolean {
  if (res.response.status !== 422) return false;
  const detail = (res.error as { detail?: unknown } | undefined)?.detail;
  return JSON.stringify(detail ?? "").includes("expected_updated_at");
}

/** A refusal because the persona changed elsewhere, told by its code, not just its 409. */
function isChangedElsewhere(res: {
  error?: unknown;
  response: Response;
}): boolean {
  const code = (res.error as { error?: unknown } | undefined)?.error;
  return res.response.status === 409 && code === "persona_changed_elsewhere";
}

/**
 * Set a persona's auto-dispatch consent (Spec 21 T09 / Spec 31 T6). Tri-state:
 * ``true`` = grant, ``false`` = decline, ``null`` = revoke back to "ask". An
 * inline settings toggle (no redirect); returns a structured error on failure so
 * the editor can revert its optimistic state.
 */
export async function setConsent(
  personaId: string,
  granted: boolean | null,
): Promise<{ error: string } | undefined> {
  const api = await serverApi();
  const res = await api.PATCH("/v1/personas/{persona_id}/consent", {
    params: { path: { persona_id: personaId } },
    body: { granted },
  });
  if (res.error !== undefined) {
    const body = res.error as { error?: string; detail?: unknown };
    return {
      error: formatDetail(body.detail, body.error ?? "consent_failed"),
    };
  }
  return undefined;
}

/**
 * Create a persona from a reviewed authoring draft (spec 10, D-10-2). Authoring
 * now returns a draft (no row); the user saves the reviewed YAML here, which
 * creates the persona and redirects to its detail page. Validation errors are
 * returned structured (redirect only on success).
 */
export async function createPersona(
  yaml: string,
): Promise<{ error: string } | undefined> {
  const api = await serverApi();
  const res = await api.POST("/v1/personas", { body: { yaml } });
  if (res.error !== undefined) {
    const body = res.error as { error?: string; detail?: unknown };
    return {
      error: formatDetail(body.detail, body.error ?? "save_failed"),
    };
  }
  // Spec M1 (M1-T7): a model the user actively picked for THIS persona becomes
  // their sticky per-user default for next time (T6's `preferred_model`).
  // Best-effort / fire-and-forget: a hiccup here must never fail or delay the
  // persona that was just successfully created. Awaited (not a detached
  // promise) because `redirect()` below throws and unwinds the call stack —
  // any code placed after it would never run, so this has to happen first.
  await stickPreferredModel(api, yaml);
  redirect(`/personas/${res.data.id}`);
}

/**
 * Best-effort PATCH of the caller's sticky model default; swallows all errors.
 *
 * Always PATCHes, with the persona's chosen model id OR explicit `null` when
 * the user left it on the tier default (design §9). A `null` is sent as an
 * explicit JSON `null`, not omitted — the API treats that as a CLEAR (pinned
 * by `test_patch_null_clears_preferred_model`) — so creating with the tier
 * default selected resets a previously-stuck choice back to clean, rather
 * than leaving a stale prior pick sticky forever.
 */
async function stickPreferredModel(
  api: Awaited<ReturnType<typeof serverApi>>,
  yaml: string,
): Promise<void> {
  try {
    const model = readPreferredModel(yamlToDoc(yaml));
    await api.PATCH("/v1/me/profile", { body: { preferred_model: model } });
  } catch {
    // never blocks/fails persona creation
  }
}
