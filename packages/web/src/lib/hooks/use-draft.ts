"use client";

import { useCallback, useEffect, useState } from "react";
import { allowDrafts, keepDraft, keptDraft } from "@/lib/chat/drafts";

/**
 * The text of the message box, which survives a page that loads anew (R9-432).
 *
 * The first render is always empty, as on the server, which cannot read the
 * browser. A message that was sent is no draft: `useWaitingMessages` has it.
 */
export function useDraft(
  conversationId: string,
): [string, (text: string) => void] {
  const [box, setBox] = useState({ conversationId, text: "" });
  const text = box.conversationId === conversationId ? box.text : "";
  const setText = useCallback(
    (next: string) => setBox({ conversationId, text: next }),
    [conversationId],
  );

  useEffect(allowDrafts, []);

  useEffect(() => {
    const kept = keptDraft(conversationId);
    if (!kept) return;
    setBox((now) =>
      now.conversationId === conversationId && now.text
        ? now
        : { conversationId, text: kept },
    );
  }, [conversationId]);

  useEffect(() => {
    keepDraft(conversationId, text);
  }, [conversationId, text]);

  return [text, setText];
}
