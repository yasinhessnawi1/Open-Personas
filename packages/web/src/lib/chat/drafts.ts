/**
 * What a person typed in a chat and the server does not have yet (R9-432).
 *
 * Kept per conversation for this tab, so a page that loads anew gives it back.
 * A conversation belongs to one account, so nobody else gets to see it.
 */
const PREFIX = "open-persona:draft:";

export interface Draft {
  /** The text in the message box. */
  text: string;
  /** Messages that were sent, but not accepted so far. */
  waiting: string[];
}

export function keepDraft(conversationId: string, draft: Draft): void {
  try {
    const key = PREFIX + conversationId;
    if (draft.text || draft.waiting.length > 0)
      window.sessionStorage.setItem(key, JSON.stringify(draft));
    else window.sessionStorage.removeItem(key);
  } catch {
    // Full or blocked: the text is still on the page.
  }
}

export function keptDraft(conversationId: string): Draft | null {
  try {
    const kept = window.sessionStorage.getItem(PREFIX + conversationId);
    return kept ? (JSON.parse(kept) as Draft) : null;
  } catch {
    return null;
  }
}

export function forgetDraft(conversationId: string): void {
  keepDraft(conversationId, { text: "", waiting: [] });
}

/** At sign-out: the next person on this computer starts with nothing. */
export function clearDrafts(): void {
  try {
    for (const key of Object.keys(window.sessionStorage)) {
      if (key.startsWith(PREFIX)) window.sessionStorage.removeItem(key);
    }
  } catch {
    // Blocked: nothing was kept.
  }
}
