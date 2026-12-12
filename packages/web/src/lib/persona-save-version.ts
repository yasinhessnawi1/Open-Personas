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
import { docToYaml, yamlToDoc } from "@/lib/persona-draft";
import { rebasePersona, type TakenValue } from "@/lib/persona-rebase";

/** The version a save edits: the YAML it started from and its `updated_at`. */
export type SaveBase = { yaml: string; updatedAt: string };

/** A save's outcome: the version it stored, or an error (a conflict says so).
 * `taken` lists the values a rebased save took from a change made elsewhere. */
export type InlineSaveResult =
  | { saved: SaveBase; taken?: TakenValue[] }
  | { error: string; conflict?: boolean };

/** A save that took values from elsewhere: what it took, the YAML it stored,
 * and the lineage the editor's document is on once it has taken them too. */
export type TakenResult = {
  taken: TakenValue[];
  stored: string;
  lineage: number;
};

/** What the editor gets back: nothing on a plain success, the values a rebased
 * save took from elsewhere (to put on screen), or the error. */
export type EditorSaveResult =
  | { error: string; conflict?: boolean }
  | TakenResult
  | undefined;

/** The lineage of a document built from the loaded version. */
export const LOADED_LINEAGE = 0;

const CHANGED_ELSEWHERE = "persona_changed_elsewhere";

/**
 * Wrap a save so each one sends the version the previous save stored (the
 * loaded one first), and saves run one after another: an autosave that fires
 * while the last one is in flight would otherwise send the old stamp and be
 * refused by the page's own earlier save. A conflict leaves the version as it
 * was, so every later save is refused too until the page reloads.
 *
 * R9-359, a save behind a rebased save: a rebased save stores more than the
 * editor sent (a tool granted in chat, a voice picked in the background). A
 * save queued while it was in flight, or built before the editor put those
 * values on screen, has a document without them, and with the fresh stamp it
 * would be accepted and write them away. So each save names its lineage: the
 * stored version the editor's document descends from (`LOADED_LINEAGE` until a
 * rebased save hands the editor a new one). The saver keeps, per lineage, the
 * document that lineage last saved, and rebases each save onto the stored
 * version before sending it: base is that document, mine the one to save,
 * theirs the stored one. Values the editor has not taken yet are taken; a
 * path changed both here and elsewhere is a conflict, and nothing is sent.
 */
export function versionedSaver(
  save: (
    yaml: string,
    avatarUrl: string | null,
    base: SaveBase | null,
  ) => Promise<InlineSaveResult>,
  loaded: SaveBase | null,
): (
  yaml: string,
  avatarUrl?: string | null,
  lineage?: number,
) => Promise<EditorSaveResult> {
  let head = loaded;
  // Per lineage, the document its last stored save sent (or, for a new
  // lineage, the version it starts from): what its next document descends from.
  const lastSaved = new Map<number, string>();
  if (loaded) lastSaved.set(LOADED_LINEAGE, loaded.yaml);
  let nextLineage = LOADED_LINEAGE + 1;
  let queue: Promise<unknown> = Promise.resolve();
  return (yaml, avatarUrl, lineage = LOADED_LINEAGE) => {
    const run = queue.then(async (): Promise<EditorSaveResult> => {
      let send = yaml;
      let taken: TakenValue[] = [];
      const from = lastSaved.get(lineage);
      if (head && from !== undefined && from !== head.yaml) {
        let rebased: ReturnType<typeof rebasePersona>;
        try {
          rebased = rebasePersona(
            yamlToDoc(from),
            yamlToDoc(yaml),
            yamlToDoc(head.yaml),
          );
        } catch {
          // Unreadable here means it cannot be checked: never send it blind.
          return { error: CHANGED_ELSEWHERE, conflict: true };
        }
        if (rebased.conflicts.length > 0)
          return { error: CHANGED_ELSEWHERE, conflict: true };
        if (rebased.taken.length > 0) {
          send = docToYaml(rebased.merged);
          taken = rebased.taken;
        }
      }
      const result = await save(send, avatarUrl ?? null, head);
      if (!("saved" in result)) return result;
      head = result.saved;
      lastSaved.set(lineage, yaml);
      const all = [...taken, ...(result.taken ?? [])];
      if (all.length === 0) return undefined;
      const fresh = nextLineage++;
      lastSaved.set(fresh, result.saved.yaml);
      return { taken: all, stored: result.saved.yaml, lineage: fresh };
    });
    queue = run.catch(() => undefined);
    return run;
  };
}
