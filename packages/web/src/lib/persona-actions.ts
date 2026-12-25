"use server";

import { redirect, unstable_rethrow } from "next/navigation";
import { getTranslations } from "next-intl/server";
import type { Notice } from "@/components/patterns/refusal-text";
import { ApiError, unwrap } from "@/lib/api/client";
import { isAnswerLost } from "@/lib/api/lost-answer";
import { readRefusal } from "@/lib/api/refusal";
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
 * the save wrote comes back for the next save, with the YAML the successful
 * PATCH actually sent. A 409 with the code `persona_changed_elsewhere` means
 * the persona changed somewhere else (a tool allowed in chat, a voice picked in
 * the background). The stored version is then fetched and the editor's
 * document rebased onto it (`rebasePersona`). When nothing collides the merged
 * document is saved once more with the fresh stamp. When something collides it
 * is a conflict, and nothing was written. When that one retry is refused too,
 * the persona changed once more in between: a race (`raced`), not a clash.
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
  const send: Send = (body, expected) =>
    patchPersona(api, personaId, body, avatarUrl, expected);
  const first = await send(yaml, base?.updatedAt);
  if (base && refusesVersionField(first)) {
    return savedOrFailure(await send(yaml, undefined), yaml, true);
  }
  if (first.error === undefined) return savedOrFailure(first, yaml);
  if (!base || !isChangedElsewhere(first)) return failure(first);
  return rebaseAndRetry(api, personaId, send, { yaml, base, refused: first });
}

type Api = Awaited<ReturnType<typeof serverApi>>;

function patchPersona(
  api: Api,
  personaId: string,
  yaml: string,
  avatarUrl: string | null | undefined,
  expected: string | undefined,
) {
  return api.PATCH("/v1/personas/{persona_id}", {
    params: { path: { persona_id: personaId } },
    body: {
      yaml,
      ...(avatarUrl ? { avatar_url: avatarUrl } : {}),
      ...(expected !== undefined ? { expected_updated_at: expected } : {}),
    },
  });
}

type PatchResult = Awaited<ReturnType<typeof patchPersona>>;
type Send = (
  yaml: string,
  expected: string | undefined,
) => Promise<PatchResult>;

function errorText(res: PatchResult): string {
  const body = (res.error ?? {}) as { error?: string; detail?: unknown };
  return formatDetail(body.detail, body.error ?? "save_failed");
}

function failure(res: PatchResult): InlineSaveResult {
  const error = errorText(res);
  if (isChangedElsewhere(res)) return { error, conflict: true };
  const { status } = res.response;
  if (status >= 500 || status === 429) return { error, again: true };
  return refusesEmptyLine(res) ? { error, emptyLine: true } : { error };
}

/** The error on show is about a text that must not be empty (a name, a fact or
 * claim just added). The schema's own words for it name no way out. */
function refusesEmptyLine(res: PatchResult): boolean {
  const detail = (res.error as { detail?: unknown } | undefined)?.detail;
  const first = Array.isArray(detail) ? detail[0] : undefined;
  return first?.type === "string_too_short" && first.input === "";
}

/** The version a PATCH stored and what it sent, or its error. */
function savedOrFailure(
  res: PatchResult,
  sent: string,
  unversioned = false,
): InlineSaveResult {
  if (res.error !== undefined || res.data === undefined) return failure(res);
  return {
    saved: { yaml: res.data.yaml, updatedAt: res.data.updated_at },
    sent,
    ...(unversioned ? { unversioned: true as const } : {}),
  };
}

/** Rebase the refused save onto the stored version and send it once more. */
async function rebaseAndRetry(
  api: Api,
  personaId: string,
  send: Send,
  save: { yaml: string; base: SaveBase; refused: PatchResult },
): Promise<InlineSaveResult> {
  const current = await api.GET("/v1/personas/{persona_id}", {
    params: { path: { persona_id: personaId } },
  });
  // A failed read, or a stored version that does not parse, says nothing about
  // a clash: a race the editor tries again, never a conflict.
  const notRead = { error: errorText(save.refused), raced: true as const };
  if (current.data === undefined) return notRead;
  if (!parses(current.data.yaml)) return notRead;
  const merged = rebasedYaml(save.base.yaml, save.yaml, current.data.yaml);
  if (merged === null) return failure(save.refused);
  // One retry only: refused again, it is a race, never looped here.
  const second = await send(merged, current.data.updated_at);
  if (isChangedElsewhere(second)) {
    return { error: errorText(second), raced: true };
  }
  return savedOrFailure(second, merged);
}

function parses(yaml: string): boolean {
  try {
    yamlToDoc(yaml);
    return true;
  } catch {
    return false;
  }
}

/** `mine` rebased onto `theirs`, or null when the two collide or do not parse. */
function rebasedYaml(base: string, mine: string, theirs: string) {
  let rebased: RebaseResult;
  try {
    rebased = rebasePersona(
      yamlToDoc(base),
      yamlToDoc(mine),
      yamlToDoc(theirs),
    );
  } catch {
    return null;
  }
  if (rebased.conflicts.length > 0) return null;
  return rebased.taken.length > 0 ? docToYaml(rebased.merged) : mine;
}

/** An API from before R9-359: a 422 that forbids `expected_updated_at` as an
 * extra field. Only that entry counts, not any text that mentions the name. */
function refusesVersionField(res: PatchResult): boolean {
  if (res.response.status !== 422) return false;
  const detail = (res.error as { detail?: unknown } | undefined)?.detail;
  if (!Array.isArray(detail)) return false;
  return detail.some((entry: { type?: unknown; loc?: unknown }) => {
    const loc = Array.isArray(entry?.loc) ? entry.loc : [];
    return (
      entry?.type === "extra_forbidden" && loc.at(-1) === "expected_updated_at"
    );
  });
}

/** A refusal because the persona changed elsewhere, told by its code, not just its 409. */
function isChangedElsewhere(res: PatchResult): boolean {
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
 * creates the persona and redirects to its detail page. When it was not created, or
 * nobody can tell, that is returned in words (redirect only on success).
 */
export async function createPersona(yaml: string): Promise<Notice | undefined> {
  const api = await serverApi();
  let personaId: string;
  try {
    const created = await unwrap(
      await api.POST("/v1/personas", { body: { yaml } }),
    );
    personaId = created.id;
  } catch (e) {
    unstable_rethrow(e); // an erased account is on its way to the goodbye page
    return whyNotCreated(e);
  }
  // Spec M1 (M1-T7): a model the user actively picked for THIS persona becomes
  // their sticky per-user default for next time (T6's `preferred_model`).
  // Best-effort / fire-and-forget: a hiccup here must never fail or delay the
  // persona that was just successfully created. Awaited (not a detached
  // promise) because `redirect()` below throws and unwinds the call stack —
  // any code placed after it would never run, so this has to happen first.
  await stickPreferredModel(api, yaml);
  redirect(`/personas/${personaId}`);
}

/** R9-430: words for the person, never a code or a technical phrase. */
async function whyNotCreated(e: unknown): Promise<Notice> {
  const t = await getTranslations("author");
  const refusal = readRefusal(e, t("createTooMany"));
  if (refusal) return refusal;
  if (isAnswerLost(e)) return { message: t("createUnknown"), see: "personas" };
  const fields =
    e instanceof ApiError && e.status === 422 ? fieldsToFix(e.detail) : "";
  if (fields) return { message: t("createValidationFailed", { fields }) };
  console.error("Could not create a persona:", e);
  return { message: t("createFailed") };
}

/** Where a 422 found something wrong, such as "identity.name, constraints.0". */
function fieldsToFix(detail: unknown): string {
  if (!Array.isArray(detail)) return "";
  return detail
    .map((entry: { loc?: unknown }) =>
      Array.isArray(entry?.loc) ? entry.loc.join(".") : "",
    )
    .filter(Boolean)
    .join(", ");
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
