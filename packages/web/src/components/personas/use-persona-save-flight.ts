"use client";

/**
 * R9-359: the persona editor's save machinery. One save in flight at a time,
 * and the page follows what was stored.
 *
 * The document on screen descends from a stored version. Each save returns the
 * YAML it actually sent (which can hold values taken from a change made
 * elsewhere, a tool allowed in chat or a voice picked in the background) and
 * the YAML the server stored (which can hold the server's own rewrite, such as
 * a default tool put back). When a save returns, both are applied to the
 * document on screen now (`followSaved`), so they show and what the user typed
 * since stays. A value from elsewhere that clashes with an edit made since is a
 * real conflict; on a clash with the server's own rewrite the screen wins,
 * because the server applies its guards again on the next save.
 *
 * An edit made while a save is in flight only marks the page dirty; nothing is
 * queued. When the flight ends, however it ended, a dirty page is saved once
 * more with the stamp of the last stored version. A real conflict shows the
 * conflict choice and sends nothing: the stored version is kept aside
 * (`waiting`), and every later save first rebases the screen onto it, so
 * undoing the clashing change lets the save through. In raw YAML mode the
 * buffer the user is typing in is never rewritten: what was stored waits, and
 * is put on the form when the user leaves raw mode or taken in at the next save.
 *
 * A retry after a rebase that is refused again is a race, not a conflict: the
 * page says it is not saved yet and tries again by itself after a short delay,
 * at most twice in a row, then shows the plain error until the next edit.
 */
import { useTranslations } from "next-intl";
import { useCallback, useEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { docToYaml, type PersonaDoc, yamlToDoc } from "@/lib/persona-draft";
import { followSaved, type RebaseResult } from "@/lib/persona-rebase";
import type { Arrival, EditorSaveResult } from "@/lib/persona-save-version";

/** How one round of saving ended. */
export type SaveOutcome =
  | { kind: "saved"; stored: boolean }
  | { kind: "conflict" }
  | { kind: "raced" }
  | { kind: "error"; error: string; again?: boolean }
  | { kind: "failed" };

export type SaveStatus = "saving" | "saved" | "error";

/** A stored version not yet on screen, with the save that stored it. */
type Waiting = { sentScreen: string; sent: string; stored: string };

/** The wait before trying again after a race, and how often in a row. */
export const RACE_RETRY_MS = 1000;
const RACE_RETRIES = 2;
const AUTOSAVE_MS = 800;
/** How often to read again when a save got in between. */
const ARRIVAL_TRIES = 5;

const SAVED: SaveOutcome = { kind: "saved", stored: true };
const NOTHING_SENT: SaveOutcome = { kind: "saved", stored: false };

/** The user is typing or choosing in a field: focus must stay there. */
function isEditing(el: Element | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  if (el.isContentEditable) return true;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName)) return true;
  return el.closest(".monaco-editor") !== null;
}

/** The screen rebased onto a waiting stored version; null when it does not parse. */
function rebaseOnto(waiting: Waiting, screen: PersonaDoc): RebaseResult | null {
  try {
    return followSaved({
      sentScreen: yamlToDoc(waiting.sentScreen),
      screen,
      sent: yamlToDoc(waiting.sent),
      stored: yamlToDoc(waiting.stored),
    });
  } catch {
    return null;
  }
}

/**
 * The document, its YAML and the YAML error. Every change goes through the
 * refs at once, so a save, or an edit handled before React renders, never
 * builds on an older document than the last change.
 */
function useDocState(
  initialDoc: PersonaDoc,
  onDocChange?: (doc: PersonaDoc) => void,
) {
  const [doc, setDoc] = useState<PersonaDoc>(initialDoc);
  const [yamlText, setYamlText] = useState(() => docToYaml(initialDoc));
  const [yamlError, setYamlError] = useState<string | null>(null);
  const docRef = useRef(doc);
  const yamlRef = useRef(yamlText);
  const errorRef = useRef(yamlError);
  const onDocChangeRef = useRef(onDocChange);
  onDocChangeRef.current = onDocChange;

  const put = useCallback((next: PersonaDoc, sync: boolean) => {
    const nextYaml = docToYaml(next);
    docRef.current = next;
    yamlRef.current = nextYaml;
    errorRef.current = null;
    const set = () => {
      setDoc(next);
      setYamlText(nextYaml);
      setYamlError(null);
    };
    // Stored values reach the screen in one synchronous render, so the form's
    // next keystroke builds on them, not on the document before.
    if (sync) flushSync(set);
    else set();
    onDocChangeRef.current?.(next);
    return nextYaml;
  }, []);
  const editDoc = useCallback((next: PersonaDoc) => put(next, false), [put]);
  const updateDoc = useCallback(
    (change: (current: PersonaDoc) => PersonaDoc) =>
      put(change(docRef.current), false),
    [put],
  );
  const showStored = useCallback((next: PersonaDoc) => put(next, true), [put]);
  const editYaml = useCallback((text: string) => {
    yamlRef.current = text;
    setYamlText(text);
    try {
      const parsed = yamlToDoc(text);
      docRef.current = parsed;
      errorRef.current = null;
      setDoc(parsed);
      setYamlError(null);
      onDocChangeRef.current?.(parsed);
    } catch (e) {
      errorRef.current = (e as Error).message;
      setYamlError(errorRef.current);
    }
  }, []);
  return {
    doc,
    yamlText,
    yamlError,
    docRef,
    yamlRef,
    errorRef,
    editDoc,
    updateDoc,
    editYaml,
    showStored,
  };
}

/**
 * The conflict choice. It keeps role=alert so it is heard. It takes focus only
 * after a press of Save and only when the user is not in a field, and scrolls
 * into view only when the user is not in a field.
 */
function useConflictBanner() {
  const [conflict, setConflict] = useState(false);
  const conflictRef = useRef<HTMLDivElement>(null);
  const focusIt = useRef(false);
  const showConflict = useCallback((pressedSave: boolean) => {
    focusIt.current = pressedSave;
    setConflict(true);
  }, []);
  const hideConflict = useCallback(() => setConflict(false), []);
  useEffect(() => {
    if (!conflict) return;
    const banner = conflictRef.current;
    if (isEditing(document.activeElement)) return;
    if (focusIt.current) banner?.focus({ preventScroll: true });
    banner?.scrollIntoView?.({ block: "nearest", behavior: "smooth" });
  }, [conflict]);
  return { conflict, conflictRef, showConflict, hideConflict };
}

export function usePersonaSaveFlight(opts: {
  initialDoc: PersonaDoc;
  onSave: (
    yaml: string,
    avatarUrl?: string | null,
  ) => Promise<EditorSaveResult>;
  autosave: boolean;
  /** A save updates a persona that exists, so it may run again; a create never does. */
  repeatable: boolean;
  /** The avatar on this page now. */
  avatar: string | null;
  /** An avatar the page knows is stored (a regeneration): never sent. */
  storedAvatar?: string | null;
  onDocChange?: (doc: PersonaDoc) => void;
  /** `retry` comes with a failed save that can work later as it is: never with
   * a refusal, which only an edit can answer, or a conflict. */
  onSaveStatus?: (
    status: SaveStatus,
    error?: string,
    retry?: () => void,
  ) => void;
}) {
  const t = useTranslations("author");
  const docs = useDocState(opts.initialDoc, opts.onDocChange);
  const banner = useConflictBanner();
  const [showYaml, setShowYaml] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const live = useRef(opts);
  live.current = opts;
  const showYamlRef = useRef(false);
  // The screen YAML known to be stored as it is: autosave skips it.
  const savedScreen = useRef<string | null>(docs.yamlText);
  // The avatar the stored persona has as far as this page knows.
  const avatarStored = useRef(opts.avatar);
  const waiting = useRef<Waiting | null>(null);
  const flight = useRef<Promise<SaveOutcome> | null>(null);
  const dirty = useRef(false);
  const pressed = useRef(false);
  const races = useRef(0);
  const raceTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const editSeq = useRef(0);

  const conflictOutcome = useCallback((): SaveOutcome => {
    banner.showConflict(pressed.current);
    return { kind: "conflict" };
  }, [banner.showConflict]);

  // Put a stored version on screen, keeping what was typed since it was sent.
  // Known as stored before it shows: the render it causes runs the autosave
  // effect at once.
  const takeIn = useCallback(
    (w: Waiting, rebased: RebaseResult) => {
      const unchanged = docs.yamlRef.current === w.sentScreen;
      waiting.current = null;
      const taken = rebased.taken.length > 0;
      const shown = taken ? docToYaml(rebased.merged) : docs.yamlRef.current;
      savedScreen.current = unchanged ? shown : null;
      if (taken) docs.showStored(rebased.merged);
    },
    [docs.yamlRef, docs.showStored],
  );

  const followStored = useCallback(
    (w: Waiting): SaveOutcome => {
      // The raw YAML buffer is the user's text, comments and all: not rewritten.
      if (showYamlRef.current || docs.errorRef.current) {
        waiting.current = w;
        banner.hideConflict();
        return SAVED;
      }
      const rebased = rebaseOnto(w, docs.docRef.current);
      if (!rebased || rebased.conflicts.length > 0) {
        waiting.current = w;
        return conflictOutcome();
      }
      takeIn(w, rebased);
      banner.hideConflict();
      return SAVED;
    },
    [docs.errorRef, docs.docRef, banner.hideConflict, conflictOutcome, takeIn],
  );

  // What to send for this screen: rebased onto a waiting stored version first.
  const planSend = useCallback(
    (screen: string): string | null => {
      const w = waiting.current;
      if (!w) return screen;
      const rebased = rebaseOnto(w, docs.docRef.current);
      if (!rebased || rebased.conflicts.length > 0) return null;
      return rebased.taken.length > 0 ? docToYaml(rebased.merged) : screen;
    },
    [docs.docRef],
  );

  const afterSave = useCallback(
    (result: EditorSaveResult, screen: string): SaveOutcome => {
      if (result && "error" in result) {
        if (result.conflict) return conflictOutcome();
        if (result.raced) return { kind: "raced" };
        return {
          kind: "error",
          error: result.emptyLine ? t("emptyLineStatus") : result.error,
          again: result.again,
        };
      }
      // A save that reports no stored version (creating a persona) ends here.
      if (!result) {
        banner.hideConflict();
        return NOTHING_SENT;
      }
      return followStored({ sentScreen: screen, ...result });
    },
    [t, banner.hideConflict, conflictOutcome, followStored],
  );

  const saveOnce = useCallback(async (): Promise<SaveOutcome> => {
    if (docs.errorRef.current) return NOTHING_SENT;
    const screen = docs.yamlRef.current;
    const avatar = live.current.avatar;
    const storedBefore = avatarStored.current;
    const avatarChanged = avatar !== storedBefore;
    const known = screen === savedScreen.current;
    if (live.current.autosave && !waiting.current && !avatarChanged && known)
      return NOTHING_SENT;
    // Known again only once this save is stored.
    savedScreen.current = null;
    const send = planSend(screen);
    if (send === null) return conflictOutcome();
    let result: EditorSaveResult;
    try {
      result = await live.current.onSave(send, avatarChanged ? avatar : null);
    } catch {
      return { kind: "failed" };
    }
    // Compare and set: an avatar stored meanwhile (a regeneration) stays.
    if (
      avatarChanged &&
      !(result && "error" in result) &&
      avatarStored.current === storedBefore
    )
      avatarStored.current = avatar;
    return afterSave(result, screen);
  }, [docs.errorRef, docs.yamlRef, planSend, conflictOutcome, afterSave]);

  // Set once the functions it calls exist, further down.
  const retryRef = useRef<() => void>(() => {});

  // Report how a save ended to the Save button and the page's status bar.
  const settle = useCallback(
    (outcome: SaveOutcome) => {
      const report = live.current.onSaveStatus;
      // Not saved yet: a try follows by itself.
      if (outcome.kind === "raced") return report?.("saving");
      if (!flight.current) setSaving(false);
      const error =
        outcome.kind === "error"
          ? outcome.error
          : outcome.kind === "failed"
            ? t("saveFailed")
            : null;
      setSaveError(error);
      if (outcome.kind === "saved") report?.("saved");
      else if (outcome.kind === "conflict")
        report?.("error", t("conflictStatus"));
      else if (outcome.kind === "error" && !outcome.again)
        report?.("error", outcome.error);
      else report?.("error", error ?? undefined, () => retryRef.current());
    },
    [t],
  );

  // HG0: the server stored a hologram by itself. Its version is taken in like
  // the result of a save, and nothing is sent. A hologram chosen here meanwhile
  // wins, any other clash is a real conflict, and raw YAML is left alone.
  const followArrival = useCallback(
    async ({ read, saver }: Arrival) => {
      for (let tries = 0; tries < ARRIVAL_TRIES; tries++) {
        if (flight.current) await flight.current;
        const base = saver.head();
        const stored = await read().catch(() => null);
        if (!base || !stored || stored.updatedAt === base.updatedAt) return;
        // A save ran while it was read, so it may be old already.
        if (flight.current || saver.head() !== base) continue;
        const screen = docs.yamlRef.current;
        const known = screen === savedScreen.current;
        const outcome = followStored({
          sentScreen:
            waiting.current?.sentScreen ?? (known ? screen : base.yaml),
          sent: stored.yaml,
          stored: stored.yaml,
        });
        saver.follow(stored);
        if (outcome.kind === "conflict") settle(outcome);
        return;
      }
    },
    [docs.yamlRef, followStored, settle],
  );

  // A race tries again by itself after a short delay, twice at most in a row;
  // then it is the plain error, and the next edit tries again.
  const requestRef = useRef<() => Promise<SaveOutcome>>(async () => SAVED);
  const afterRace = useCallback(
    (outcome: SaveOutcome): SaveOutcome => {
      if (outcome.kind !== "raced") {
        races.current = 0;
        return outcome;
      }
      if (races.current >= RACE_RETRIES) {
        races.current = 0;
        return { kind: "failed" };
      }
      races.current += 1;
      const seq = editSeq.current;
      raceTimer.current = setTimeout(() => {
        raceTimer.current = null;
        void requestRef.current().then((o) => {
          if (editSeq.current === seq) settle(o);
        });
      }, RACE_RETRY_MS);
      return outcome;
    },
    [settle],
  );

  // At most one save in flight. A request while one flies marks the page dirty
  // and gets that flight's outcome; when the flight ends, however it ended, it
  // saves once more (never for a create).
  const requestSave = useCallback(
    (pressedSave = false): Promise<SaveOutcome> => {
      if (pressedSave) pressed.current = true;
      if (flight.current) {
        dirty.current = true;
        return flight.current;
      }
      if (raceTimer.current) clearTimeout(raceTimer.current);
      raceTimer.current = null;
      const run = (async () => {
        let outcome: SaveOutcome;
        try {
          do {
            dirty.current = false;
            outcome = await saveOnce();
          } while (dirty.current && live.current.repeatable);
        } finally {
          flight.current = null;
          dirty.current = false;
          pressed.current = false;
        }
        return afterRace(outcome);
      })();
      flight.current = run;
      return run;
    },
    [saveOnce, afterRace],
  );
  requestRef.current = requestSave;
  // R9-367: the same save again, without waiting for an edit.
  retryRef.current = () => {
    // Nothing is sent while the raw YAML does not parse; mending it saves by itself.
    if (docs.errorRef.current)
      return live.current.onSaveStatus?.("error", t("yamlInvalidStatus"));
    const seq = editSeq.current;
    live.current.onSaveStatus?.("saving");
    void requestSave().then((o) => {
      if (editSeq.current === seq) settle(o); // a newer edit reports instead
    });
  };

  useEffect(
    () => () => {
      if (raceTimer.current) clearTimeout(raceTimer.current);
    },
    [],
  );

  // A regenerated avatar is stored: it is never sent, and an upload not yet
  // saved is dropped. Before the autosave effect, which reads it.
  useEffect(() => {
    if (opts.storedAvatar !== undefined)
      avatarStored.current = opts.storedAvatar;
  }, [opts.storedAvatar]);

  useAutosave({
    on: opts.autosave,
    yamlText: docs.yamlText,
    yamlError: docs.yamlError,
    avatar: opts.avatar,
    known: () =>
      docs.yamlRef.current === savedScreen.current &&
      live.current.avatar === avatarStored.current,
    start: () => {
      const seq = ++editSeq.current;
      live.current.onSaveStatus?.("saving");
      return () =>
        void requestSave().then((o) => {
          if (editSeq.current === seq) settle(o); // a newer edit reports instead
        });
    },
    // An edit undone before its save started: the screen is stored again.
    undone: () => {
      if (!flight.current && !raceTimer.current)
        live.current.onSaveStatus?.("saved");
    },
  });

  const save = useCallback(async () => {
    if (docs.errorRef.current) return;
    setSaving(true);
    setSaveError(null);
    settle(await requestSave(true));
  }, [docs.errorRef, requestSave, settle]);

  // Leaving raw YAML mode puts the stored values that were waiting on the form.
  const toggleRaw = useCallback(() => {
    const leaving = showYamlRef.current;
    showYamlRef.current = !leaving;
    setShowYaml(!leaving);
    const w = waiting.current;
    // While a save is on its way its answer puts them there, with what it found.
    if (!leaving || !w || docs.errorRef.current || flight.current) return;
    const rebased = rebaseOnto(w, docs.docRef.current);
    if (!rebased || rebased.conflicts.length > 0) banner.showConflict(false);
    else takeIn(w, rebased);
  }, [docs.errorRef, docs.docRef, banner.showConflict, takeIn]);

  return {
    doc: docs.doc,
    yamlText: docs.yamlText,
    yamlError: docs.yamlError,
    editDoc: docs.editDoc,
    updateDoc: docs.updateDoc,
    followArrival,
    editYaml: docs.editYaml,
    showYaml,
    toggleRaw,
    conflict: banner.conflict,
    conflictRef: banner.conflictRef,
    dismissConflict: banner.hideConflict,
    saving,
    saveError,
    save,
  };
}

/**
 * Autosave: any change to the (valid) YAML or the avatar debounces into the
 * same single save. The first render never saves, and stored values just put
 * on screen are already stored.
 */
function useAutosave(args: {
  on: boolean;
  yamlText: string;
  yamlError: string | null;
  avatar: string | null;
  known: () => boolean;
  start: () => () => void;
  undone: () => void;
}) {
  const firstRender = useRef(true);
  // A save timer is armed and has not fired.
  const pending = useRef(false);
  const live = useRef(args);
  live.current = args;
  // biome-ignore lint/correctness/useExhaustiveDependencies: yamlText + avatar ARE the save inputs; the ref carries the rest.
  useEffect(() => {
    if (!args.on) return;
    if (firstRender.current) {
      firstRender.current = false;
      return;
    }
    if (args.yamlError) return;
    if (live.current.known()) {
      if (pending.current) live.current.undone();
      pending.current = false;
      return;
    }
    const fire = live.current.start();
    pending.current = true;
    const timer = setTimeout(() => {
      pending.current = false;
      fire();
    }, AUTOSAVE_MS);
    return () => clearTimeout(timer);
  }, [args.on, args.yamlText, args.avatar, args.yamlError]);
}
