"use client";

import { useEffect } from "react";
import type { ChatMessageView } from "@/components/chat/message-element";
import { keepWaiting, keptWaiting } from "@/lib/chat/drafts";
import { restoreWaiting, waitingMessages } from "@/lib/chat/unsent";

/**
 * Messages the server has not accepted survive a page that loads anew (R9-432).
 *
 * They come back in the chat as unsent ones, not in the message box: the server
 * may have them, and only an unsent message is looked up before it goes again.
 */
export function useWaitingMessages(
  conversationId: string,
  messages: readonly ChatMessageView[],
  setMessages: (
    update: (shown: ChatMessageView[]) => ChatMessageView[],
  ) => void,
): void {
  useEffect(() => {
    const kept = keptWaiting(conversationId);
    if (kept.length > 0) setMessages((shown) => restoreWaiting(shown, kept));
  }, [conversationId, setMessages]);

  // As text, so that an answer that streams in does not write it again each time.
  const waiting = JSON.stringify(waitingMessages(messages));
  useEffect(() => {
    keepWaiting(conversationId, JSON.parse(waiting));
  }, [conversationId, waiting]);
}
