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

/** A save's outcome: the version it stored and the YAML its successful PATCH
 * actually sent (after any rebase onto a change made elsewhere), or an error.
 * `conflict` marks a change elsewhere that cannot be combined with this one;
 * `raced` marks a retry after a rebase refused again because the persona
 * changed once more in between. `again` marks one that says nothing about the
 * persona itself (a server error, too many requests), so the same save can work
 * later. `emptyLine` marks a refusal because a line in the form is empty.
 * `unversioned` marks a save the API took only
 * without `expected_updated_at` (an API from before R9-359). */
export type InlineSaveResult =
  | { saved: SaveBase; sent: string; unversioned?: true }
  | SaveFailure;

type SaveFailure = {
  error: string;
  conflict?: boolean;
  raced?: boolean;
  again?: boolean;
  emptyLine?: boolean;
};

/** What the editor gets back: the YAML the save stored (which can differ from
 * what was sent: defaults the server put back) and the YAML it actually sent
 * (which can differ from the screen: values taken from a change made
 * elsewhere), the error, or nothing from a save that reports no stored version. */
export type EditorSaveResult =
  | { stored: string; sent: string }
  | SaveFailure
  | undefined;

export interface VersionedSaver {
  (yaml: string, avatarUrl?: string | null): Promise<EditorSaveResult>;
  /** The version the next save will name. */
  head(): SaveBase | null;
  /** The page took in a version it did not save itself. */
  follow(version: SaveBase): void;
}

/** HG0: the server stored something for this persona by itself (its hologram).
 * `read` gets the stored version as it is now. */
export interface Arrival {
  read: () => Promise<SaveBase | null>;
  saver: Pick<VersionedSaver, "head" | "follow">;
}

/**
 * Wrap a save so each one sends the version the previous save stored (the
 * loaded one first). A refused save leaves the version as it was. The editor
 * keeps at most one save in flight, so this holds no queue.
 *
 * Once the API has taken a save only without `expected_updated_at` (the web
 * deployed before the API), no later save from this page sends it.
 */
export function versionedSaver(
  save: (
    yaml: string,
    avatarUrl: string | null,
    base: SaveBase | null,
  ) => Promise<InlineSaveResult>,
  loaded: SaveBase | null,
): VersionedSaver {
  let head = loaded;
  let versioned = true;
  const saver = async (yaml: string, avatarUrl?: string | null) => {
    const result = await save(yaml, avatarUrl ?? null, versioned ? head : null);
    if (!("saved" in result)) return result;
    if (result.unversioned) versioned = false;
    head = result.saved;
    return { stored: result.saved.yaml, sent: result.sent };
  };
  return Object.assign(saver, {
    head: () => head,
    follow: (version: SaveBase) => {
      head = version;
    },
  });
}
