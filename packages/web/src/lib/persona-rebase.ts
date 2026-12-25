/**
 * R9-359: the persona editor saves the whole document, and a save from a page
 * loaded before a change made elsewhere (a tool allowed in chat, a voice picked
 * in the background) is refused with 409 `persona_changed_elsewhere`. Most of
 * the time the two changes touch different things: the user renamed the
 * persona while a voice was picked. This rebases the editor's document onto
 * the stored one so the save can go through without losing either change.
 *
 * base is the version the editor started from (loaded or last saved), mine is
 * the editor's document now, theirs is the stored document now. Each path
 * through nested mappings is compared on its own; anything that is not a
 * mapping on all three sides (a list of facts, a string, a number) is one value.
 * The exception is a list of names (tools, skills): when both sides changed it,
 * what each side added and removed applies. For any other path: mine equal to base takes theirs; theirs equal to base
 * takes mine; mine equal to theirs takes it; anything else is a real conflict,
 * and the caller shows the conflict choice instead of saving.
 *
 * Pure: no I/O, no mutation of its inputs.
 */
import type { PersonaDoc } from "@/lib/persona-draft";

/** A path through nested mappings, one key per level. */
export type DocPath = string[];

export type RebaseResult = {
  /** The rebased document. With conflicts it holds mine at those paths. */
  merged: PersonaDoc;
  /** Paths changed elsewhere that the editor did not touch; put them on screen. */
  taken: DocPath[];
  /** Paths both sides changed in different ways. */
  conflicts: DocPath[];
};

type Mapping = Record<string, unknown>;

function isMapping(value: unknown): value is Mapping {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** Structural equality for parsed YAML (mappings, lists, scalars). */
export function sameValue(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length)
      return false;
    return a.every((item, i) => sameValue(item, b[i]));
  }
  if (isMapping(a) && isMapping(b)) {
    const keys = Object.keys(a).filter((k) => a[k] !== undefined);
    const otherKeys = Object.keys(b).filter((k) => b[k] !== undefined);
    if (keys.length !== otherKeys.length) return false;
    return keys.every((k) => sameValue(a[k], b[k]));
  }
  if (a instanceof Date && b instanceof Date)
    return a.getTime() === b.getTime();
  return false;
}

/** HG0: a figure and its design belong together, so this is one value. One chosen
 * here wins over one the server made meanwhile, which is the server's rule too. */
const HOLOGRAM = "identity.hologram";

/** Top level lists that are sets of names, not one value (R9-366). */
const NAME_LISTS: readonly string[] = ["tools", "skills"];

/** The names in a list; an absent list is empty, anything else is not a list of names. */
function namesIn(value: unknown): string[] | null {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value)) return null;
  return value.every((v) => typeof v === "string") ? value : null;
}

/**
 * Merge a list of names changed on both sides: mine, without what they removed,
 * then what they added. A name in base can only be removed and one not in base
 * only added, so the two sides never clash. Null when one is not a list of names.
 */
function mergeNames(
  base: unknown,
  mine: unknown,
  theirs: unknown,
): string[] | null {
  const [was, here, there] = [namesIn(base), namesIn(mine), namesIn(theirs)];
  if (!was || !here || !there) return null;
  const kept = here.filter((n) => !was.includes(n) || there.includes(n));
  const added = there.filter((n) => !was.includes(n) && !here.includes(n));
  return [...kept, ...added];
}

function mergeAt(
  path: DocPath,
  base: unknown,
  mine: unknown,
  theirs: unknown,
  taken: DocPath[],
  conflicts: DocPath[],
): unknown {
  const hologram = path.join(".") === HOLOGRAM;
  if (!hologram && isMapping(base) && isMapping(mine) && isMapping(theirs)) {
    const out: Mapping = {};
    const keys = [...Object.keys(mine)];
    for (const k of Object.keys(theirs)) if (!keys.includes(k)) keys.push(k);
    for (const k of Object.keys(base)) if (!keys.includes(k)) keys.push(k);
    for (const k of keys) {
      const value = mergeAt(
        [...path, k],
        base[k],
        mine[k],
        theirs[k],
        taken,
        conflicts,
      );
      if (value !== undefined) out[k] = value;
    }
    return out;
  }
  if (sameValue(mine, base)) {
    if (!sameValue(theirs, base)) taken.push(path);
    return theirs;
  }
  if (sameValue(theirs, base) || sameValue(mine, theirs)) return mine;
  if (hologram) return mine;
  if (path.length === 1 && NAME_LISTS.includes(path[0])) {
    const names = mergeNames(base, mine, theirs);
    if (names) {
      if (!sameValue(names, mine)) taken.push(path);
      return names;
    }
  }
  conflicts.push(path);
  return mine;
}

/** Rebase the editor's document (mine) onto the stored one (theirs). */
export function rebasePersona(
  base: PersonaDoc,
  mine: PersonaDoc,
  theirs: PersonaDoc,
): RebaseResult {
  const taken: DocPath[] = [];
  const conflicts: DocPath[] = [];
  const merged = mergeAt([], base, mine, theirs, taken, conflicts);
  return { merged: isMapping(merged) ? merged : {}, taken, conflicts };
}

/** The documents of one save, for `followSaved`. */
export type SavedDocs = {
  /** The screen the save was built from. */
  sentScreen: PersonaDoc;
  /** The screen now (it can hold edits made while the save was in flight). */
  screen: PersonaDoc;
  /** What the save actually sent, after any rebase onto a change elsewhere. */
  sent: PersonaDoc;
  /** What the server stored, which can hold its own rewrite of what was sent. */
  stored: PersonaDoc;
};

/**
 * Apply what a save stored to the screen now, in two steps. First the values
 * the save took from elsewhere (base: the screen it was built from, theirs:
 * what it actually sent): a clash with an edit made since is a real conflict.
 * Then the server's own rewrite, such as a default tool put back (base: what
 * was sent, theirs: what was stored): on a clash the screen wins, because the
 * server applies its guards again on the next save.
 */
export function followSaved(docs: SavedDocs): RebaseResult {
  const elsewhere = rebasePersona(docs.sentScreen, docs.screen, docs.sent);
  if (elsewhere.conflicts.length > 0) return elsewhere;
  const rewrite = rebasePersona(docs.sent, elsewhere.merged, docs.stored);
  return {
    merged: rewrite.merged,
    taken: [...elsewhere.taken, ...rewrite.taken],
    conflicts: [],
  };
}
