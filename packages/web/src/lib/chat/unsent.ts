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
  /**
   * The words of that message, when `edits` is an id only this page knows. Another
   * page finds the message by them.
   */
  editsWords?: string;
  /**
   * Set once the page has loaded anew (R9-432), when what is on screen no longer
   * tells what was there before the request. The last saved message it followed,
   * and how many messages with the same words this page had sent after that one.
   */
  since?: { id: string | null; same: number };
  /**
   * R9-405: the persona's last message on the page when these words were sent. They
   * answer that one, whatever is on the page when they are sent again.
   */
  lastShown?: string;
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

/**
 * R9-405: the saved id of the persona's last message on the page, which a yes is about.
 * None when the page does not know it: an earlier one would be a guess.
 */
export function lastShownId(
  shown: readonly ChatMessageView[],
): string | undefined {
  const last = shown.filter((m) => m.role === "assistant" && !m.unsent).at(-1);
  if (!last) return undefined;
  if (last.savedId !== undefined) return last.savedId ?? undefined;
  return isOwnId(last.id) ? undefined : last.id;
}

/** The words of the unsent pair that `id` belongs to, whichever of its rows that is. */
export function unsentQuestion(
  shown: readonly ChatMessageView[],
  id: string,
): ChatMessageView | undefined {
  const unsent = shown.find((m) => m.id === id)?.unsent;
  return unsent && shown.find((m) => m.unsent === unsent);
}

/** Both rows of an unsent message. */
export function unsentPair(question: ChatMessageView): ChatMessageView[] {
  const { unsent } = question;
  return [question, { id: ownId(), role: "assistant", content: "", unsent }];
}

/**
 * An edited question as an unsent message under the one it replaced. It has the id of
 * that one until its turn ends (`sending`), and then its own (`editedFrom`).
 */
export function asUnsentEdit(m: ChatMessageView): ChatMessageView | undefined {
  const edits = m.sending && !isOwnId(m.id) ? m.id : m.editedFrom;
  if (m.unsent || !edits) return undefined;
  return {
    id: m.sending?.pair ?? `${OWN}${m.id}`,
    role: "user",
    content: m.content,
    unsent: { maybeSaved: m.content, edits },
  };
}

/**
 * The unsent rows that go back under a fresh copy of the saved conversation.
 *
 * A request that broke off may have arrived: its words are then among the saved
 * questions that are not on screen yet, once this page's own sent questions (on
 * screen under their own ids) have taken theirs. One from before the page loaded
 * anew is looked for after the message it followed instead (`since`). A pair that
 * arrived is dropped, so it is not sent twice. If its words were changed since, it
 * becomes an edit of the message that arrived.
 *
 * The turn of an edit that ends without a word is undone by the server: the message it
 * replaced is there again, or one that another tab replaced it with since. The new words
 * then go under it as an unsent message.
 */
export function stillUnsent(
  shown: readonly ChatMessageView[],
  saved: readonly ChatMessageView[],
): ChatMessageView[] {
  const onScreen = new Set(shown.map((m) => m.id));
  const taken = new Set<string>();
  /** Where the saved copy of an own message can be. */
  const candidates = (edits?: string, since?: Unsent["since"]) => {
    if (!since) return saved.filter((m) => !onScreen.has(m.id));
    // An edit names the message it replaced, so no other can be taken for it.
    if (edits || since.id === null) return saved;
    // When the message it followed was replaced since, nothing came after it.
    const at = saved.findIndex((m) => m.id === since.id);
    return at === -1 ? [] : saved.slice(at + 1);
  };
  const takeSaved = (
    words: string,
    edits?: string,
    since?: Unsent["since"],
  ) => {
    const found = candidates(edits, since)
      .filter(
        (m) =>
          m.role === "user" && m.content === words && m.editedFrom === edits,
      )
      .slice(edits ? 0 : (since?.same ?? 0))
      .find((m) => !taken.has(m.id));
    if (found) taken.add(found.id);
    return found?.id;
  };

  const savedAs = new Map<string, string | undefined>();
  for (const m of shown) {
    if (m.role === "user" && !m.unsent && isOwnId(m.id)) {
      savedAs.set(m.id, takeSaved(m.content));
    }
  }

  /** The saved id of the message that an edit is about. */
  const editedId = ({ edits, editsWords }: Unsent) => {
    if (!edits || !isOwnId(edits)) return edits;
    const last = saved.filter((m) => m.role === "user").at(-1);
    return (
      savedAs.get(edits) ??
      (last && last.content === editsWords ? last.id : edits)
    );
  };

  /** An edit whose turn the server has undone, as the unsent message it is now. */
  const undone = (
    m: ChatMessageView,
    reply?: ChatMessageView,
  ): ChatMessageView | undefined => {
    const edit = asUnsentEdit(m);
    const old = edit?.unsent?.edits;
    // Its words may be on screen as an unsent message already.
    if (!edit || !old || onScreen.has(edit.id)) return undefined;
    const back = saved.find((s) => s.id === old);
    if (back) {
      const stands = !m.sending && saved.some((s) => s.id === m.id);
      return stands || back.content === m.content ? undefined : edit;
    }
    // Once it was read as saved, only an edit of the old message tells that it was
    // undone. Otherwise it was edited itself, like one whose answer had begun.
    const gone = m.sending
      ? !reply?.content && !takeSaved(m.content, old)
      : saved.some((s) => s.id !== m.id && s.editedFrom === old);
    return gone ? { ...edit, unsent: {} } : undefined;
  };

  const still = new Map<Unsent, Unsent>();
  for (const { role, content, unsent } of shown) {
    if (role !== "user" || !unsent) continue;
    const edits = editedId(unsent);
    const arrived =
      unsent.maybeSaved === undefined
        ? undefined
        : takeSaved(unsent.maybeSaved, edits, unsent.since);
    if (!arrived) still.set(unsent, { ...unsent, edits });
    else if (content !== unsent.maybeSaved)
      still.set(unsent, { edits: arrived });
  }
  return shown.flatMap((m, i) => {
    const edit = undone(m, shown[i + 1]);
    if (edit) return unsentPair(edit);
    const unsent = m.unsent && still.get(m.unsent);
    return unsent ? [{ ...m, unsent }] : [];
  });
}

/** A question the server has not accepted, as it is kept for a page that loads anew. */
export type WaitingMessage = Pick<
  ChatMessageView,
  "id" | "content" | "images" | "documents"
> & { unsent: Unsent };

/**
 * The questions the server has not accepted, as far as this page knows: unsent
 * ones, and one that is on its way. An edit is on its way until its turn has ended,
 * and comes back as an unsent one under the message it replaces.
 */
export function waitingMessages(
  shown: readonly ChatMessageView[],
): WaitingMessage[] {
  const waiting: WaitingMessage[] = [];
  let id: string | null = null;
  let accepted: string[] = [];
  for (const [i, m] of shown.entries()) {
    if (!isOwnId(m.id)) {
      id = m.id;
      accepted = [];
    }
    if (m.role !== "user") continue;
    const reply = shown[i + 1];
    const running = reply?.streaming || reply?.streamingStatus === "running";
    const edit = m.sending || running ? asUnsentEdit(m) : undefined;
    const { id: ownRow, unsent } = edit ?? {
      id: m.id,
      unsent:
        m.unsent ?? (m.sending && { maybeSaved: m.content, ...m.sending }),
    };
    if (!unsent) {
      accepted.push(m.content);
      continue;
    }
    const words = unsent.maybeSaved;
    waiting.push({
      id: ownRow,
      content: m.content,
      images: edit ? undefined : m.images,
      documents: edit ? undefined : m.documents,
      unsent:
        words === undefined || unsent.since
          ? unsent
          : {
              ...unsent,
              since: { id, same: accepted.filter((w) => w === words).length },
            },
    });
  }
  // An edit whose end was not read can be there twice: as it was sent, and with the
  // words it was given since.
  return waiting.filter(
    (m, i) => !waiting.slice(i + 1).some((n) => n.id === m.id),
  );
}

/** Put kept messages back under the conversation, except those that arrived. */
export function restoreWaiting(
  shown: readonly ChatMessageView[],
  kept: readonly WaitingMessage[],
): ChatMessageView[] {
  const onScreen = new Set(shown.map((m) => m.id));
  const rows = kept
    .filter((m) => !onScreen.has(m.id))
    .flatMap((m) => unsentPair({ ...m, role: "user" }));
  return [...shown, ...stillUnsent(rows, shown)];
}
