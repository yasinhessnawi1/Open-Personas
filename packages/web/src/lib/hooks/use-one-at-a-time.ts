"use client";

import { useCallback, useRef } from "react";

/** Runs `work` once the work given before it has ended, and settles as `work` does. */
export type OneAtATime = <T>(work: () => Promise<T>) => Promise<T>;

/**
 * A queue for work that must not run side by side, such as the documents of one person:
 * the API reads one of them at a time and refuses the ones that wait too long. Work that
 * fails does not stop what comes after it.
 */
export function useOneAtATime(): OneAtATime {
  const last = useRef<Promise<unknown>>(Promise.resolve());
  return useCallback(<T>(work: () => Promise<T>): Promise<T> => {
    const run = last.current.then(work);
    last.current = run.catch(() => undefined);
    return run;
  }, []);
}
