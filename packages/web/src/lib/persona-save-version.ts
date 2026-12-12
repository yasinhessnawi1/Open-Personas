/**
 * R9-359: the persona editor saves the whole document, so a save from a page
 * loaded before a tool grant in chat or a new voice would write over it. Each
 * save therefore names the version it edits: the YAML it started from and that
 * version's `updated_at`, sent back as `expected_updated_at`. The API refuses a
 * save whose stamp is no longer the stored one (409 `persona_changed_elsewhere`).
 *
 * The stamp is kept as the exact string the API gave. A JS `Date` holds
 * milliseconds and the stamp has microseconds, so parsing it would lose them
 * and every save would be refused.
 */

/** The version a save edits: the YAML it started from and its `updated_at`. */
export type SaveBase = { yaml: string; updatedAt: string };

/** A save's outcome: the version it stored, or an error (a conflict says so). */
export type InlineSaveResult =
  | { saved: SaveBase }
  | { error: string; conflict?: boolean };

/** What the editor gets back: nothing on success, else the error. */
export type EditorSaveResult =
  | { error: string; conflict?: boolean }
  | undefined;

/**
 * Wrap a save so each one sends the version the previous save stored (the
 * loaded one first), and saves run one after another: an autosave that fires
 * while the last one is in flight would otherwise send the old stamp and be
 * refused by the page's own earlier save. A conflict leaves the version as it
 * was, so every later save is refused too until the page reloads.
 */
export function versionedSaver(
  save: (
    yaml: string,
    avatarUrl: string | null,
    base: SaveBase | null,
  ) => Promise<InlineSaveResult>,
  loaded: SaveBase | null,
): (yaml: string, avatarUrl?: string | null) => Promise<EditorSaveResult> {
  let base = loaded;
  let queue: Promise<unknown> = Promise.resolve();
  return (yaml, avatarUrl) => {
    const run = queue.then(async (): Promise<EditorSaveResult> => {
      const result = await save(yaml, avatarUrl ?? null, base);
      if ("saved" in result) {
        base = result.saved;
        return undefined;
      }
      return result;
    });
    queue = run.catch(() => undefined);
    return run;
  };
}
