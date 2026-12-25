"use client";

import { useCallback, useEffect, useState } from "react";
import type { ChatMessageView } from "@/components/chat/message-element";
import { keepDraft, keptDraft } from "@/lib/chat/drafts";
import { isOwnId, wordsNotAccepted } from "@/lib/chat/unsent";

/**
 * The text of the message box, which survives a page that loads anew (R9-432).
 *
 * A message that was sent leaves the box but stays kept until the server has it,
 * and comes back into the box if the page loads anew before that. The first
 * render is always empty, as on the server, which cannot read the browser.
 */
export function useDraft(
  conversationId: string,
  messages: ChatMessageView[],
): [string, (text: string) => void] {
  const [box, setBox] = useState({ conversationId, text: "" });
  const text = box.conversationId === conversationId ? box.text : "";
  const setText = useCallback(
    (next: string) => setBox({ conversationId, text: next }),
    [conversationId],
  );

  // biome-ignore lint/correctness/useExhaustiveDependencies: once per conversation, with the messages it opened with
  useEffect(() => {
    const kept = keptDraft(conversationId);
    if (!kept) return;
    // The page may have closed before it heard that the message was accepted.
    const saved = [...messages]
      .reverse()
      .find((m) => m.role === "user" && !isOwnId(m.id));
    const waiting = kept.waiting.filter((words) => words !== saved?.content);
    const restored = [...waiting, kept.text].filter(Boolean).join("\n\n");
    setBox((now) =>
      now.conversationId === conversationId && now.text
        ? now
        : { conversationId, text: restored },
    );
  }, [conversationId]);

  const waiting = JSON.stringify(wordsNotAccepted(messages));
  useEffect(() => {
    keepDraft(conversationId, { text, waiting: JSON.parse(waiting) });
  }, [conversationId, text, waiting]);

  return [text, setText];
}
