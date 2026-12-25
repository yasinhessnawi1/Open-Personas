import type { ChatMessageView } from "@/components/chat/message-element";
import { ApiError } from "@/lib/api/client";

/**
 * R9-429: a message that could not be sent stays on screen, marked, until it is
 * sent. Both rows of the pair (the words and their empty reply) carry the same
 * `Unsent`.
 */
export interface Unsent {
  /**
   * The words of a request that broke off. The server may have saved them all
   * the same, so it is asked before they are sent again.
   */
  maybeSaved?: string;
  /** The saved message these words were to replace (an edit). */
  edits?: string;
}

/** What is read of a saved message here (the API's `MessageView`). */
interface SavedMessage {
  id: string;
  role: string;
  content: string;
  channel?: Record<string, unknown> | null;
}

const OWN = "own-";

/** An id for a row this page adds itself. The next reload brings the server's. */
export function ownId(): string {
  return `${OWN}${crypto.randomUUID()}`;
}

/** Whether a row still has the id this page gave it. */
export function isOwnId(id: string): boolean {
  return id.startsWith(OWN);
}

/**
 * Whether the server said no before it saved anything (out of credits, too many
 * turns, too long). Without an answer, behind a gateway's 5xx, or with a turn
 * already running (409), the message may have been saved.
 */
export function wasRefused(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status >= 400 &&
    error.status < 500 &&
    error.status !== 409
  );
}

/** The words of the unsent pair that `id` belongs to, whichever of its rows that is. */
export function unsentQuestion(
  shown: readonly ChatMessageView[],
  id: string,
): ChatMessageView | undefined {
  const unsent = shown.find((m) => m.id === id)?.unsent;
  return unsent && shown.find((m) => m.unsent === unsent);
}

/**
 * The unsent rows that go back under a fresh copy of the saved conversation.
 *
 * A request that broke off may have arrived: its words are then among the saved
 * questions that are not on screen yet, once this page's own sent questions (on
 * screen under their own ids) have taken theirs. Such a pair is dropped, so it
 * is not sent twice. If its words were changed since, it becomes an edit of the
 * message that arrived.
 */
export function stillUnsent(
  shown: readonly ChatMessageView[],
  saved: readonly SavedMessage[],
): ChatMessageView[] {
  const onScreen = new Set(shown.map((m) => m.id));
  const unseen = saved.filter((m) => m.role === "user" && !onScreen.has(m.id));
  const takeSaved = (words: string, edits?: string) => {
    const at = unseen.findIndex(
      (m) => m.content === words && m.channel?.edited_from === edits,
    );
    return at === -1 ? undefined : unseen.splice(at, 1)[0].id;
  };

  const savedAs = new Map<string, string | undefined>();
  for (const m of shown) {
    if (m.role === "user" && !m.unsent && isOwnId(m.id)) {
      savedAs.set(m.id, takeSaved(m.content));
    }
  }

  const still = new Map<Unsent, Unsent>();
  for (const { role, content, unsent } of shown) {
    if (role !== "user" || !unsent) continue;
    const edits = unsent.edits && (savedAs.get(unsent.edits) ?? unsent.edits);
    const arrived =
      unsent.maybeSaved === undefined
        ? undefined
        : takeSaved(unsent.maybeSaved, edits);
    if (!arrived) still.set(unsent, { ...unsent, edits });
    else if (content !== unsent.maybeSaved)
      still.set(unsent, { edits: arrived });
  }
  return shown.flatMap((m) => {
    const unsent = m.unsent && still.get(m.unsent);
    return unsent ? [{ ...m, unsent }] : [];
  });
}

/**
 * The words of the messages the server has not accepted, as far as this page
 * knows: unsent ones, and one whose answer has not begun.
 */
export function wordsNotAccepted(shown: readonly ChatMessageView[]): string[] {
  return shown.flatMap((m, i) => {
    if (m.role !== "user") return [];
    const reply = shown[i + 1];
    const opening =
      isOwnId(m.id) &&
      reply?.streaming &&
      !reply.content &&
      !reply.events?.length;
    return m.unsent || opening ? [m.content] : [];
  });
}
