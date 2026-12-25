import type { WaitingMessage } from "@/lib/chat/unsent";

/**
 * What a person wrote in a chat and the server does not have yet (R9-432): the
 * text in the message box, and the messages that were sent but not accepted.
 *
 * Kept per conversation for this tab, so a page that loads anew gives it back.
 * A conversation belongs to one account, so nobody else gets to see it.
 */
const TEXT = "open-persona:draft:";
const WAITING = "open-persona:waiting:";

function keep(key: string, value: string): void {
  try {
    if (value) window.sessionStorage.setItem(key, value);
    else window.sessionStorage.removeItem(key);
  } catch {
    // Full or blocked: it is still on the page. What was kept before is older than
    // that, so it must not come back in its place.
    try {
      window.sessionStorage.removeItem(key);
    } catch {
      // Blocked: nothing was kept.
    }
  }
}

function kept(key: string): string | null {
  try {
    return window.sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

export function keepDraft(conversationId: string, text: string): void {
  keep(TEXT + conversationId, text);
}

export function keptDraft(conversationId: string): string | null {
  return kept(TEXT + conversationId);
}

export function keepWaiting(
  conversationId: string,
  waiting: readonly WaitingMessage[],
): void {
  keep(
    WAITING + conversationId,
    waiting.length > 0 ? JSON.stringify(waiting) : "",
  );
}

export function keptWaiting(conversationId: string): WaitingMessage[] {
  try {
    return JSON.parse(kept(WAITING + conversationId) ?? "[]");
  } catch {
    return [];
  }
}

export function forgetDraft(conversationId: string): void {
  keepDraft(conversationId, "");
  keepWaiting(conversationId, []);
}

/** At sign-out: the next person on this computer starts with nothing. */
export function clearDrafts(): void {
  try {
    for (const key of Object.keys(window.sessionStorage)) {
      if (key.startsWith(TEXT) || key.startsWith(WAITING))
        window.sessionStorage.removeItem(key);
    }
  } catch {
    // Blocked: nothing was kept.
  }
}
