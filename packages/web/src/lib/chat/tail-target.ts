/**
 * R9-025 leg C — v1 conversation-TAIL-only scope: which rendered message (if
 * any) is eligible for regenerate (the last assistant message) or edit (the
 * last user message, allowing for its own trailing assistant reply — the
 * normal completed-turn shape). Mirrors the api's
 * `chat_service._tail_target` rule exactly, applied to the CLIENT's rendered
 * message list, so the retry/edit action-bar buttons render ONLY on the tail
 * — no branching of older history (a future tree-semantics feature).
 *
 * Pure + framework-free (no React) so it's directly unit-testable. chat-
 * window.tsx's message-map loop uses the first two to decide
 * whether to wire `onRetryMessage` / `onEditMessage` for each row, or pass
 * `undefined`, by message-action-bar.tsx's existing "omit to hide" contract.
 * use-chat.ts uses the third to find what was pressed in the saved conversation.
 *
 * R9-429: an unsent message is not part of the conversation yet, so its rows never
 * count here. The last saved answer keeps its buttons above them.
 */

import { isOwnId } from "./unsent";

export interface TailMessageLike {
  role: string;
  unsent?: unknown;
}

/** What the conversation has after `index`. */
function sentAfter(
  messages: readonly TailMessageLike[],
  index: number,
): TailMessageLike[] {
  return messages.slice(index + 1).filter((m) => !m.unsent);
}

/** True iff `messages[index]` is the conversation's CURRENT last assistant message. */
export function isLastAssistantMessage(
  messages: readonly TailMessageLike[],
  index: number,
): boolean {
  const message = messages[index];
  return (
    message?.role === "assistant" &&
    !message.unsent &&
    sentAfter(messages, index).length === 0
  );
}

/**
 * True iff `messages[index]` is the conversation's CURRENT last user message —
 * either the true last message, or the second-to-last when the last is that
 * user message's OWN assistant reply (the normal completed-turn shape; that
 * reply is superseded too on an edit).
 */
export function isLastUserMessage(
  messages: readonly TailMessageLike[],
  index: number,
): boolean {
  const message = messages[index];
  if (message?.role !== "user" || message.unsent) return false;
  const [reply, ...more] = sentAfter(messages, index);
  return !reply || (reply.role === "assistant" && more.length === 0);
}

interface Message extends TailMessageLike {
  id: string;
  content: string;
}

/**
 * The saved message a Retry (on a reply) or an Edit (on a question) is about.
 * Undefined when it no longer ends the conversation, because another tab went on
 * or the answer was already renewed: nothing is sent then (R9-429).
 *
 * A row this page added itself gets the server's id only at the next reload. It
 * is the saved tail when that has the same question.
 */
export function savedTailTarget<T extends Message>(
  saved: readonly T[],
  shown: readonly Message[],
  id: string,
  role: "user" | "assistant",
): T | undefined {
  const isTail = role === "user" ? isLastUserMessage : isLastAssistantMessage;
  const at = saved.findIndex((_, i) => isTail(saved, i));
  const tail = saved[at];
  if (!isOwnId(id)) return tail?.id === id ? tail : undefined;
  const back = role === "user" ? 0 : 1;
  const asked = shown[shown.findIndex((m) => m.id === id) - back]?.content;
  return asked !== undefined && asked === saved[at - back]?.content
    ? tail
    : undefined;
}

/**
 * Whether the person wrote anything after `index` (R9-441). A question the
 * persona asked there has its answer then, and shows no buttons.
 */
export function isAnswered(
  messages: readonly TailMessageLike[],
  index: number,
): boolean {
  return sentAfter(messages, index).some((m) => m.role === "user");
}
