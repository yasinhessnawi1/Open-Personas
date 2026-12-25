"use client";

import { useCallback, useEffect, useState } from "react";

/**
 * Text someone is writing that survives a reload of the page (R9-432).
 *
 * It is kept for this tab under `key`, and an empty text removes it. Without a key
 * nothing is kept. The first render is always empty, as on the server, which cannot
 * read the browser's storage.
 */
export function useSessionText(
  key: string | null,
): [string, (next: string) => void] {
  const [text, setText] = useState("");

  useEffect(() => {
    if (!key) return;
    try {
      const kept = window.sessionStorage.getItem(key);
      if (kept) setText((typed) => typed || kept);
    } catch {
      // This browser blocks storage, so nothing was kept.
    }
  }, [key]);

  const change = useCallback(
    (next: string) => {
      setText(next);
      if (!key) return;
      try {
        if (next) window.sessionStorage.setItem(key, next);
        else window.sessionStorage.removeItem(key);
      } catch {
        // Full or blocked: the text is still on the page.
      }
    },
    [key],
  );

  return [text, change];
}
