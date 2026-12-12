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
 * mapping on all three sides (a list such as tools, a string, a number) is one
 * value. For each path: mine equal to base takes theirs; theirs equal to base
 * takes mine; mine equal to theirs takes it; anything else is a real conflict,
 * and the caller shows the conflict choice instead of saving.
 *
 * Pure: no I/O, no mutation of its inputs.
 */
import type { PersonaDoc } from "@/lib/persona-draft";

/** A path through nested mappings, one key per level. */
export type DocPath = string[];

/** A value taken from the stored document: what it is now and what it was. */
export type TakenValue = { path: DocPath; value?: unknown; was?: unknown };

export type RebaseResult = {
  /** The rebased document (only meaningful with no conflicts). */
  merged: PersonaDoc;
  /** Values changed elsewhere that the editor did not touch; put them on screen. */
  taken: TakenValue[];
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

function mergeAt(
  path: DocPath,
  base: unknown,
  mine: unknown,
  theirs: unknown,
  taken: TakenValue[],
  conflicts: DocPath[],
): unknown {
  if (isMapping(base) && isMapping(mine) && isMapping(theirs)) {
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
    if (!sameValue(theirs, base))
      taken.push({ path, value: theirs, was: base });
    return theirs;
  }
  if (sameValue(theirs, base) || sameValue(mine, theirs)) return mine;
  conflicts.push(path);
  return mine;
}

/** Rebase the editor's document (mine) onto the stored one (theirs). */
export function rebasePersona(
  base: PersonaDoc,
  mine: PersonaDoc,
  theirs: PersonaDoc,
): RebaseResult {
  const taken: TakenValue[] = [];
  const conflicts: DocPath[] = [];
  const merged = mergeAt([], base, mine, theirs, taken, conflicts);
  return { merged: isMapping(merged) ? merged : {}, taken, conflicts };
}
