"use client";

import { useCallback, useState } from "react";

/** How a new avatar came: uploaded on this page, or already stored by the API
 * (a regeneration). */
export type AvatarChange = "uploaded" | "stored";

/**
 * R9-359: the persona page's avatar. `shown` is the one the page shows.
 * `edit` is the one the editor's save carries; the editor sends it only when it
 * differs from the stored one. `stored` is the one the page knows is stored:
 * after a regeneration both the page and the editor treat the regenerated
 * avatar as stored, so an upload whose save did not go through is dropped and
 * never sent over it.
 */
export function useAvatarEdits(initial: string | null) {
  const [shown, setShown] = useState(initial);
  const [edit, setEdit] = useState(initial);
  const [stored, setStored] = useState<string | null | undefined>(undefined);
  const onChange = useCallback((url: string | null, how?: AvatarChange) => {
    setShown(url);
    setEdit(url);
    if (how === "stored") setStored(url);
  }, []);
  return { shown, edit, stored, onChange };
}
