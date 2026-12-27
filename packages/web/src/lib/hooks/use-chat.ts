"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useAuth } from "@/auth";
import type { ChatMessageView } from "@/components/chat/message-element";
import { ApiError, createApiClient, unwrap } from "@/lib/api/client";
import { readHelpLine } from "@/lib/api/refusal";
import type { components } from "@/lib/api/schema";
import { persistedToView, reduceChatEvent } from "@/lib/chat/reduce-chat-event";
import { savedTailTarget } from "@/lib/chat/tail-target";
import {
  parseTurnError,
  savedTurnEndedCleanly,
  savedTurnError,
  type TurnError,
} from "@/lib/chat/turn-error";
import {
  asUnsentEdit,
  isOwnId,
  lastShownId,
  ownId,
  stillUnsent,
  type Unsent,
  unsentPair,
  unsentQuestion,
  wasRefused,
} from "@/lib/chat/unsent";
import { consumeSSE, type RawSSEEvent } from "@/lib/sse";
import type { ProactiveProposal } from "@/lib/sse-types";
import { parseChatEvent } from "@/lib/sse-types";
import { useActiveWork } from "@/lib/work/active-work-context";
import { useWaitingMessages } from "./use-waiting-messages";

const API = process.env.NEXT_PUBLIC_API_BASE_URL ?? "http://localhost:8000";
const TEMPLATE = process.env.NEXT_PUBLIC_CLERK_JWT_TEMPLATE;

/**
 * F3 (T06) — workspace reference for an attached image. Mirrors the API's
 * `ImageRef` shape exactly; the composer (T19) maps successful uploads
 * (`ImageAttachment.state === "success"`) onto this shape before passing
 * the array to `send()`. Store-by-reference: NEVER a base64 data URI.
 */
export type ImageRef = components["schemas"]["ImageRef"];

/**
 * Spec 35 — a document attached to a turn, carried on the optimistic user
 * message so the file is visible in the thread. Display-only (the backend reads
 * the document from conversation context; it isn't re-sent in the request body).
 */
export type AttachedDoc = {
  doc_ref: string;
  filename: string;
  format: string;
  size_bytes: number | null;
  pages_without_text?: string | null;
};

// TC0: a stop answered 404 is asked again while the stream is still open (see `stop`).
const STOP_RETRY_MS = 500;
const STOP_ATTEMPTS = 30;
// TC0: how long an accepted stop waits for the stream to end before it stops listening.
const STOP_END_MS = 5000;

type Patch = (fn: (a: ChatMessageView) => ChatMessageView) => void;

/** How long the saved conversation may take, before it counts as not read (R9-429). */
const READ_MS = 20_000;

/** What `work` gives, unless it takes longer than `ms`. Its signal ends it then. */
function within<T>(
  ms: number,
  work: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const limit = AbortSignal.timeout(ms);
  return Promise.race([
    work(limit),
    new Promise<never>((_, reject) => {
      limit.addEventListener("abort", () => reject(limit.reason));
    }),
  ]);
}

type SavedMessage = components["schemas"]["MessageView"];

/** Why the last turn, or the attempt at one, ended badly (R9-430). */
interface Failure {
  /** The turn's own `error` frame, when one arrived (R9-316 / ASK-50). */
  turnError?: TurnError;
  /** What the request threw, when it was refused or broke off. */
  cause?: unknown;
  /** The saved conversation was loaded because of it. */
  reloaded?: boolean;
  /** What refused it is over; only the help line beside it still counts (R9-493). */
  over?: boolean;
}

/** A 409: another answer was still running. */
function isBusy(cause: unknown): boolean {
  return cause instanceof ApiError && cause.status === 409;
}

/** What a reattach has to know about the request before it. */
interface ReattachOptions {
  /**
   * R9-429: the request broke off before its first frame, so it may never have
   * arrived. This is the message that is gone from the conversation once it has:
   * the unsent one, or the one a rerun replaces. While it is still there, so is
   * the failure.
   */
  about?: string;
  /**
   * R9-442: the answer on screen whose stream broke off. The page gave it its id,
   * and the live turn has the server's.
   */
  reply?: string;
}

/** How a reload maps the saved conversation onto the view. */
interface ReloadOptions {
  /**
   * R9-333: drop the tail reply's saved outcome in the same update. A rerun
   * (regenerate, edit) is about to replace that reply, so its delivered notice
   * must not come back for a render between the reload and the rerun.
   */
  clearTailOutcome?: boolean;
}

/** The view without its saved outcome (a rerun is replacing the reply). */
function withoutTurnOutcome(view: ChatMessageView): ChatMessageView {
  const { turnOutcome: _replaced, ...rest } = view;
  return rest;
}

/**
 * Apply ONE SSE frame from a turn's stream to the assistant turn (Spec P1 T7).
 *
 * Extracted so the originating POST stream (`send`) AND the reattach tail
 * (`reattach` → `…/active-turn/events`) share the exact same frame handling —
 * the reattach is the same proven streaming code, not a fork. Returns the parsed
 * {@link TurnError} when the worker emitted an `error` frame (a turn that failed
 * server-side) so the caller can surface it and stop; `null` otherwise.
 */
function applyTurnFrame(raw: RawSSEEvent, patch: Patch): TurnError | null {
  // The detached worker emits an `error` frame on a server-side turn failure
  // (Spec P1) before ending the stream; surface it rather than silently stopping.
  // R9-316 / ASK-50: its code tells a delivered-but-unsaved answer apart.
  if (raw.event === "error") return parseTurnError(raw.data);
  const ev = parseChatEvent(raw);
  if (!ev) return null;
  // Spec P3 (P3-D-3): the live path folds through the SAME pure `reduceChatEvent`
  // the persisted-log reconstruction uses — one reducer, so the live union and the
  // persisted shape cannot drift. The reduction logic is unchanged from the old
  // inline body (verified byte-identical render).
  patch((a) => reduceChatEvent(a, ev));
  return null;
}

/**
 * Chat state + SSE streaming (spec §4.2) + persistent/resumable turns (Spec P1).
 *
 * On send: optimistically append the user turn + a streaming assistant turn,
 * then consume the SSE stream from the detached turn (`chunk` → accumulate,
 * `tool_calling`/`tool_result` → cards, `done` → tier).
 *
 * Spec P1 — the turn now runs server-side detached, so it survives navigation:
 * - The active stream's `AbortController` is aborted on UNMOUNT (navigate away),
 *   which stops the fetch but NOT the server-side turn — it keeps running.
 * - On MOUNT/return, `reattach()` asks `GET …/active-turn`; if a turn is live it
 *   marks the assistant turn streaming and resubscribes to `…/active-turn/events`
 *   (the same frame handling as send), then RECONCILES via the persisted history
 *   on stream end so the final content is authoritative (no gap/double survives a
 *   completed turn).
 */
export function useChat(
  conversationId: string,
  initial: ChatMessageView[],
  personaId: string,
) {
  const { getToken } = useAuth();
  const [messages, showMessages] = useState<ChatMessageView[]>(initial);
  // The list as it is now. The state above follows at the next render, too late
  // for what is decided right after a change (R9-429: was this message saved?).
  const messagesRef = useRef(messages);
  const setMessages = useCallback(
    (update: (shown: ChatMessageView[]) => ChatMessageView[]) => {
      messagesRef.current = update(messagesRef.current);
      showMessages(messagesRef.current);
    },
    [],
  );
  // Before the mount effect below, so its reload sees what this puts back.
  useWaitingMessages(conversationId, messages, setMessages);
  const [streaming, setStreaming] = useState(false);
  // Cleared when the next turn starts.
  const [failure, setFailure] = useState<Failure | null>(null);
  // Spec P1: the active turn's fetch controller — aborted on unmount so a
  // navigate-away stops the stream WITHOUT cancelling the detached server turn.
  const abortRef = useRef<AbortController | null>(null);
  // Spec P3 (P3-D-5b): a ref mirror of `streaming`, so the reattach in-flight
  // guard reads the CURRENT value synchronously. `send`'s disconnect-recovery
  // calls reattach from its catch right after `setStreaming(false)` — the state
  // update hasn't re-rendered yet, so a guard on the `streaming` state closure
  // would still read `true` and bail. The ref is set imperatively at those seams.
  const streamingRef = useRef(false);
  // TC0: a stop is in progress, from the press until the saved turn is shown.
  // The ref lets a second press in the same tick see it.
  const [stopping, setStopping] = useState(false);
  const stoppingRef = useRef(false);
  // Resolves a stop's wait for the stream to end.
  const onStreamEnd = useRef<(() => void) | null>(null);
  // TC0: the server's id of the message the latest turn writes, so a stop that
  // arrives late cannot end the next answer. Until a new turn's stream opens this is
  // the previous turn's id, which the server answers with a 404, and `stop` asks again.
  const turnMessageId = useRef<string | null>(null);
  const noteTurnId = useCallback((response: Response) => {
    turnMessageId.current = response.headers.get("X-Turn-Message-Id");
  }, []);
  // How many turns this page has begun, so a reload can tell that one began
  // while it was reading.
  const turnsRef = useRef(0);
  // R9-405: what the page shows now. `send` tells the server the last message of the persona
  // on it, so a yes counts only for a question this page has shown. Not `messagesRef`,
  // which is ahead of the page.
  const shownRef = useRef<ChatMessageView[]>(initial);
  useEffect(() => {
    shownRef.current = messages;
  }, [messages]);
  // Latest `reattach`, so `send`'s 409 path + the mount effect call it without a
  // dependency cycle / re-running on every `streaming` toggle.
  const reattachRef = useRef<(opts?: ReattachOptions) => Promise<void>>(
    async () => {},
  );

  // Spec P1 (D-P1-v7-indicator): advertise the in-progress turn to the app-level
  // active-work session so the conversation row / global bar show a "working"
  // cue. Register while streaming; unregister when the turn ENDS WHILE MOUNTED.
  // Deliberately NO unmount cleanup — a navigate-away must KEEP the indicator (the
  // turn keeps running server-side); the provider's poll clears it on completion.
  const { registerChat, unregisterChat } = useActiveWork();
  useEffect(() => {
    streamingRef.current = streaming;
    if (!streaming) onStreamEnd.current?.();
    if (streaming) registerChat({ conversationId, personaId });
    else unregisterChat(conversationId);
  }, [streaming, conversationId, personaId, registerChat, unregisterChat]);

  const token = useCallback(
    () => getToken(TEMPLATE ? { template: TEMPLATE } : undefined),
    [getToken],
  );

  /**
   * Take the page's one turn. Null while another runs, also for a second press
   * in the same tick, which would not see `streaming` yet (R9-429).
   */
  const begin = useCallback((): AbortController | null => {
    if (streamingRef.current) return null;
    streamingRef.current = true;
    setStreaming(true);
    turnsRef.current += 1;
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    return ctrl;
  }, []);

  /** Give it back, so that the next one (or a reattach) can begin. */
  const end = useCallback((ctrl: AbortController) => {
    if (abortRef.current === ctrl) abortRef.current = null;
    streamingRef.current = false;
    setStreaming(false);
  }, []);

  /**
   * Show a fresh copy of the saved conversation, with what could not be sent
   * still under it (R9-429).
   */
  const showSaved = useCallback(
    (saved: readonly SavedMessage[], opts?: ReloadOptions) => {
      setMessages((prev) => {
        const prevById = new Map(prev.map((m) => [m.id, m]));
        const views = saved.map((m) => {
          // P3-D-5b merge-not-replace: when the persisted log is absent (legacy /
          // NULL row) but we already hold a rich in-memory turn for this id, KEEP
          // the rich version rather than overwriting it with the text-only render.
          // (A just-streamed turn always has `events`, so this guards mixed
          // histories: the literal "preserve already-rendered rich turns" rule.)
          if (!m.events || m.events.length === 0) {
            const prevMsg = prevById.get(m.id);
            if (
              prevMsg &&
              ((prevMsg.events?.length ?? 0) > 0 ||
                (prevMsg.tools?.length ?? 0) > 0)
            ) {
              return { ...prevMsg, brokeOff: undefined };
            }
          }
          return persistedToView(m);
        });
        const tail = views.at(-1);
        if (opts?.clearTailOutcome && tail?.turnOutcome) {
          views[views.length - 1] = withoutTurnOutcome(tail);
        }
        return [...views, ...stillUnsent(prev, views)];
      });
    },
    [setMessages],
  );

  const reload = useCallback(
    async (opts?: ReloadOptions) => {
      const turn = turnsRef.current;
      const read = async (signal: AbortSignal) => {
        const jwt = await token();
        const client = createApiClient(() => Promise.resolve(jwt));
        return unwrap(
          await client.GET("/v1/conversations/{conversation_id}", {
            params: { path: { conversation_id: conversationId } },
            signal,
          }),
        );
      };
      const conv = await within(READ_MS, read);
      // A malformed / empty GET that lacks `messages` rejects here, for the caller's
      // `.catch`, and leaves what is on screen alone.
      const incoming = conv.messages;
      if (!Array.isArray(incoming)) {
        throw new Error("reload: conversation GET returned no messages array");
      }
      // Spec P3 (P3-D-4/5a): reconstruct the interleaved view from the persisted
      // ordered log via the SHARED `persistedToView`, the one mapper that replaced
      // the old two divergent text-only maps. This is what makes a refresh /
      // conversation-switch / reconnect-reconcile reproduce the rich turn instead of
      // flattening it to text (the "disappears by itself" bug). On the P1 reattach
      // reconcile (stream end) this STRICTLY IMPROVES the old behaviour: the
      // authoritative final still wins, it just no longer drops the rich content.
      // R9-429: a turn that began while this was read is not in it, so showing it
      // would take that turn's message off the screen.
      if (turnsRef.current === turn) showSaved(incoming, opts);
      // R9-025 leg C: the RAW server list (real persisted ids), returned so
      // `regenerate` / `editAndRerun` can resolve their tail target's REAL id.
      return incoming;
    },
    [conversationId, token, showSaved],
  );

  const send = useCallback(
    async (
      content: string,
      attachedImages: ImageRef[] = [],
      attachedDocs: AttachedDoc[] = [],
      // R9-429: set when words written earlier are sent again.
      again?: Unsent,
    ) => {
      if (!content.trim()) return;
      const ctrl = begin();
      if (!ctrl) return;
      setFailure(null);
      const userId = ownId();
      const asstId = ownId();
      const lastShown = again ? again.lastShown : lastShownId(shownRef.current);
      setMessages((m) => [
        ...m,
        // F3 (T06): the optimistic user-turn carries `images` so the bubble can
        // render the just-attached image inline before the server echoes it back.
        // Spec 35: `documents` ride the same optimistic turn (display-only).
        {
          id: userId,
          role: "user",
          content,
          images: attachedImages.length > 0 ? attachedImages : undefined,
          documents: attachedDocs.length > 0 ? attachedDocs : undefined,
          sending: { lastShown },
        },
        {
          id: asstId,
          role: "assistant",
          content: "",
          tools: [],
          // F2 D-F2-15: events[] preserves stream order for interleaved render.
          events: [],
          streaming: true,
        },
      ]);

      const patch: Patch = (fn) =>
        setMessages((m) => m.map((msg) => (msg.id === asstId ? fn(msg) : msg)));

      // Whether the stream delivered a frame, so the turn exists server side.
      let opened = false;
      const accepted = () =>
        setMessages((m) =>
          m.map((msg) =>
            msg.id === userId ? { ...msg, sending: undefined } : msg,
          ),
        );
      try {
        const jwt = await token();
        // F3 (T06) — store-by-reference: omit `images` entirely (NOT `[]`) when
        // empty (the server's min_length=1 validator rejects an empty list). The
        // body carries ONLY workspace_path + media_type, never base64 bytes.
        const requestBody: {
          content: string;
          images?: ImageRef[];
          last_message_id?: string;
        } = {
          content,
        };
        if (attachedImages.length > 0) requestBody.images = attachedImages;
        if (lastShown) requestBody.last_message_id = lastShown;
        for await (const raw of consumeSSE(
          `${API}/v1/conversations/${conversationId}/messages`,
          {
            method: "POST",
            headers: {
              Authorization: `Bearer ${jwt}`,
              "Content-Type": "application/json",
            },
            body: JSON.stringify(requestBody),
            signal: ctrl.signal,
          },
          noteTurnId,
        )) {
          if (!opened) accepted();
          opened = true;
          const frame = applyTurnFrame(raw, patch);
          if (frame) {
            setFailure({ turnError: frame });
            break;
          }
        }
        if (!opened) accepted();
        patch((a) => ({ ...a, streaming: false, working: false }));
        end(ctrl);
      } catch (e) {
        // Navigate-away aborts the fetch — the detached turn keeps running; do
        // NOT mark the turn failed or reload (the next mount reattaches).
        if ((e as Error)?.name === "AbortError") return;
        // Released now, so the recovery reattach below isn't bailed by the
        // in-flight guard.
        end(ctrl);
        patch((a) => ({ ...a, streaming: false, working: false }));
        if (!opened) {
          // R9-429: not sent, as far as this page knows. It stays, marked, and
          // Retry and Edit on it send it again.
          const unsent: Unsent = wasRefused(e)
            ? { lastShown }
            : { maybeSaved: content, lastShown };
          setMessages((m) =>
            m.map((msg) =>
              msg.id === userId || msg.id === asstId
                ? { ...msg, unsent, sending: undefined }
                : msg,
            ),
          );
        }
        // A 409 means a turn is already active for this conversation (one-active-
        // turn): the reattach below shows it, and the notice says to wait for it.
        setFailure({ cause: e });
        // Spec P3 (P3-D-5b): unless the server said no, the detached turn may
        // STILL be running (P1). Route through reattach: resubscribe to the live
        // tail if it's live; if it already finished, the active-turn 404 falls
        // through to the saved conversation. That also shows whether a message
        // with no answer to its request arrived all the same (R9-429).
        if (!wasRefused(e))
          await reattachRef
            .current(opened ? { reply: asstId } : { about: userId })
            .catch(() => {});
      } finally {
        if (abortRef.current === ctrl) abortRef.current = null;
      }
    },
    [conversationId, token, noteTurnId, begin, end, setMessages],
  );

  /**
   * R9-025 leg C — regenerate: a REAL server-side retry of the tail assistant
   * reply (`POST …/messages/{id}/regenerate`), replacing the wave-2a
   * client-side echo-resend the owner rejected ("the LLM is now confused" —
   * the old reply was never excluded from context). The API supersedes the
   * target and re-runs the SAME preceding user turn with the old reply
   * provably absent from the prompt.
   *
   * `reload()` runs FIRST: `send()`'s optimistic assistant turn carries an id
   * of this page's own until the next natural reload reconciles it with
   * the server's real persisted id (`send()` itself never reloads on clean
   * completion) — the MOST common regenerate click (right after a reply just
   * finished streaming) would otherwise target an id the server has never
   * heard of. `savedTailTarget` finds the reply that was clicked in the saved
   * conversation, and nothing is sent when it is no longer the last one. Nor when
   * the answer broke off here and the server has all of it, or still writes it
   * (R9-429): that one is shown, and only the next press asks for another.
   *
   * Streams the SAME frame shapes as `send()` via the identical
   * `applyTurnFrame` reducer, replacing the target bubble'S content IN PLACE
   * (same array slot, same id) rather than appending a new one — the visual
   * "replaced, not duplicated" contract the api's supersede filtering backs.
   */
  const regenerate = useCallback(
    async (assistantMessageId: string) => {
      const shown = messagesRef.current;
      const ctrl = begin();
      if (!ctrl) return;
      setFailure(null);
      const fresh = await reload({ clearTailOutcome: true }).catch(() => null);
      if (ctrl.signal.aborted) return;
      const target =
        fresh && savedTailTarget(fresh, shown, assistantMessageId, "assistant");
      const status = target?.streaming_status;
      const pressed = shown.find((m) => m.id === assistantMessageId);
      const unread =
        (pressed?.brokeOff || pressed?.streamingStatus === "running") &&
        (status === "complete" || status === "running");
      if (!target || unread) {
        end(ctrl);
        // Renewed already, or another tab went on: the reload shows that, and an
        // answer that still runs is followed.
        if (fresh) await reattachRef.current().catch(() => {});
        else setFailure({});
        return;
      }
      const targetId = target.id;

      setMessages((m) =>
        m.map((msg) =>
          msg.id === targetId
            ? {
                ...msg,
                content: "",
                tools: [],
                events: [],
                streaming: true,
                working: false,
                // R9-333: the rerun replaces the reply, and its saved outcome with it.
                turnOutcome: undefined,
                savedId: null,
              }
            : msg,
        ),
      );

      const patch: Patch = (fn) =>
        setMessages((m) =>
          m.map((msg) => (msg.id === targetId ? fn(msg) : msg)),
        );

      // Whether the stream delivered a frame, so the turn exists server side.
      let opened = false;
      try {
        const jwt = await token();
        for await (const raw of consumeSSE(
          `${API}/v1/conversations/${conversationId}/messages/${targetId}/regenerate`,
          {
            method: "POST",
            headers: { Authorization: `Bearer ${jwt}` },
            signal: ctrl.signal,
          },
          noteTurnId,
        )) {
          opened = true;
          const frame = applyTurnFrame(raw, patch);
          if (frame) {
            setFailure({ turnError: frame });
            break;
          }
        }
        patch((a) => ({ ...a, streaming: false, working: false }));
        end(ctrl);
        // Reconcile the NEW reply's real id + persisted content — the clean-
        // completion reload send() itself skips, but regenerate needs (the
        // NEXT regenerate click must resolve a REAL id again).
        await reload().catch(() => {});
      } catch (e) {
        if ((e as Error)?.name === "AbortError") return;
        end(ctrl);
        patch((a) => ({ ...a, streaming: false, working: false }));
        // R9-429: no new answer came, so the old one goes back in its place.
        if (!opened) showSaved(fresh);
        setFailure({ cause: e });
        if (!wasRefused(e))
          await reattachRef
            .current(opened ? { reply: targetId } : { about: targetId })
            .catch(() => {});
      } finally {
        if (abortRef.current === ctrl) abortRef.current = null;
      }
    },
    [
      conversationId,
      token,
      noteTurnId,
      begin,
      end,
      setMessages,
      showSaved,
      reload,
    ],
  );

  /** The read before an unsent message is sent is over. */
  const stopLooking = useCallback(
    (id: string) =>
      setMessages((m) =>
        m.map((msg) => (msg.id === id ? { ...msg, looking: undefined } : msg)),
      ),
    [setMessages],
  );

  /**
   * R9-025 leg C — edit-and-rerun: save an edit to the LAST user message and
   * immediately re-run (`PATCH …/messages/{id}/edit`). The API supersedes the
   * old user+reply pair and starts a brand-new turn on the edited content —
   * the OLD wording is excluded from the next prompt exactly like a
   * regenerated reply is.
   *
   * Same `reload()`-first id reconciliation as `regenerate` (see its
   * docstring). R9-429: the new wording is on screen as an unsent message (`again`
   * is the id of one that is there already) until the update that writes it into the
   * edited row. When the edit is not taken, or its turn ends without a word, the old
   * pair goes back in place and the wording under it (`stillUnsent`).
   * False when the conversation could not be read, so nothing was sent.
   */
  const editAndRerun = useCallback(
    async (userMessageId: string, newContent: string, again?: string) => {
      const trimmed = newContent.trim();
      if (!trimmed) return;
      const shown = messagesRef.current;
      const ctrl = begin();
      if (!ctrl) return;
      setFailure(null);
      const pair = again ?? ownId();
      setMessages((m) =>
        again
          ? m.map((msg) =>
              msg.id === pair
                ? { ...msg, content: trimmed, looking: true }
                : msg,
            )
          : [
              ...m,
              ...unsentPair({
                id: pair,
                role: "user",
                content: trimmed,
                looking: true,
                unsent: {
                  edits: userMessageId,
                  editsWords: isOwnId(userMessageId)
                    ? shown.find((msg) => msg.id === userMessageId)?.content
                    : undefined,
                },
              }),
            ],
      );
      const fresh = await reload({ clearTailOutcome: true }).catch(() => null);
      if (ctrl.signal.aborted) return;
      // None when the words had arrived after all.
      const unsent = messagesRef.current.find((m) => m.id === pair)?.unsent;
      const target =
        fresh &&
        unsent?.edits &&
        savedTailTarget(fresh, shown, unsent.edits, "user");
      if (!unsent || !target) {
        end(ctrl);
        stopLooking(pair);
        if (!fresh) {
          setFailure({});
          return false;
        }
        // Another tab went on: there is nothing left to replace (see regenerate).
        const alone: Unsent = {};
        setMessages((m) =>
          m.map((msg) =>
            unsent && msg.unsent === unsent ? { ...msg, unsent: alone } : msg,
          ),
        );
        await reattachRef.current().catch(() => {});
        return;
      }
      const targetId = target.id;
      const oldReply = fresh.at(-1)?.role === "assistant" && fresh.at(-1)?.id;
      const asstId = oldReply || ownId();

      setMessages((prev) =>
        prev.flatMap((msg) => {
          if (msg.unsent === unsent || msg.id === oldReply) return [];
          if (msg.id !== targetId) return [msg];
          return [
            { ...msg, content: trimmed, sending: { pair } },
            {
              ...prev.find((m) => m.id === oldReply),
              id: asstId,
              role: "assistant",
              content: "",
              tools: [],
              events: [],
              streaming: true,
              working: false,
              // R9-333: the rerun replaces the reply and its saved outcome.
              turnOutcome: undefined,
              savedId: null,
            },
          ];
        }),
      );

      const patch: Patch = (fn) =>
        setMessages((m) => m.map((msg) => (msg.id === asstId ? fn(msg) : msg)));

      // Whether the stream delivered a frame, so the turn exists server side.
      let opened = false;
      try {
        const jwt = await token();
        for await (const raw of consumeSSE(
          `${API}/v1/conversations/${conversationId}/messages/${targetId}/edit`,
          {
            method: "PATCH",
            headers: {
              Authorization: `Bearer ${jwt}`,
              "Content-Type": "application/json",
            },
            body: JSON.stringify({ content: trimmed }),
            signal: ctrl.signal,
          },
          noteTurnId,
        )) {
          opened = true;
          const frame = applyTurnFrame(raw, patch);
          if (frame) {
            setFailure({ turnError: frame });
            break;
          }
        }
        patch((a) => ({ ...a, streaming: false, working: false }));
        end(ctrl);
        await reload().catch(() => {});
      } catch (e) {
        if ((e as Error)?.name === "AbortError") return;
        end(ctrl);
        patch((a) => ({ ...a, streaming: false, working: false }));
        if (!opened) showSaved(fresh);
        setFailure({ cause: e });
        if (!wasRefused(e))
          await reattachRef
            .current(opened ? { reply: asstId } : { about: targetId })
            .catch(() => {});
      } finally {
        if (abortRef.current === ctrl) abortRef.current = null;
      }
    },
    [
      conversationId,
      token,
      noteTurnId,
      begin,
      end,
      setMessages,
      showSaved,
      stopLooking,
      reload,
    ],
  );

  /**
   * TC0: stop the streaming answer. The server keeps the text so far and marks
   * the turn `cancelled`; the stream then just ends, so the saved conversation
   * is reloaded to show how the turn really ended (it may have completed first).
   *
   * A 404 means no turn is running: it has just ended, or it has not started
   * yet (Stop pressed while the message is still being sent). The stream tells
   * them apart, so the request is repeated while the stream stays open.
   *
   * An accepted stop whose stream does not end (a second tab can take its last
   * frames, or the connection hangs) stops listening after a few seconds, shows the
   * saved conversation, and follows the turn again if it is still running.
   *
   * Resolves `false` when the answer could not be stopped and still runs.
   */
  const stop = useCallback(async (): Promise<boolean> => {
    // Each turn has its own controller; leaving the page aborts it.
    const turn = abortRef.current;
    if (!turn || !streamingRef.current || stoppingRef.current) return true;
    const running = () => abortRef.current === turn && streamingRef.current;
    stoppingRef.current = true;
    setStopping(true);
    let gaveUp = false;
    try {
      const client = createApiClient(token);
      for (let attempt = 1; running(); attempt += 1) {
        const status = await client
          .POST("/v1/conversations/{conversation_id}/active-turn/cancel", {
            params: {
              path: { conversation_id: conversationId },
              query: { message_id: turnMessageId.current ?? undefined },
            },
          })
          .then(
            (r) => r.response.status,
            () => 0, // the request itself failed
          );
        if (status === 202 || !running()) break;
        if (status !== 404 || attempt === STOP_ATTEMPTS) return false;
        await new Promise((resolve) => setTimeout(resolve, STOP_RETRY_MS));
      }
      if (running()) {
        await new Promise<void>((resolve) => {
          onStreamEnd.current = resolve;
          setTimeout(resolve, STOP_END_MS);
        });
      }
      gaveUp = running() && !turn.signal.aborted;
      if (gaveUp) {
        turn.abort();
        end(turn);
        // Also when the reload below fails: the answer must not look alive.
        setMessages((m) =>
          m.map((msg) =>
            msg.streaming ? { ...msg, streaming: false, working: false } : msg,
          ),
        );
      }
      if (gaveUp || !turn.signal.aborted) await reload().catch(() => {});
      if (gaveUp) void reattachRef.current().catch(() => {});
      return true;
    } finally {
      onStreamEnd.current = null;
      if (gaveUp || !turn.signal.aborted) {
        stoppingRef.current = false;
        setStopping(false);
      }
    }
  }, [conversationId, token, end, setMessages, reload]);

  // Spec P1 — reattach to a live turn on mount/return. Detect via
  // `GET …/active-turn` (404 ⇒ nothing live), mark the assistant turn streaming,
  // resubscribe to the live tail, then reconcile via persisted history on end.
  // R9-333 review: after a lost stream, reload the saved conversation; when its
  // tail reply finished cleanly, the failure assumed when the stream broke is
  // cleared (the answer is all there, and a Retry would charge it again).
  // R9-429: not while the message that failed is still there (`about`): then the
  // tail reply is an older one, and says nothing about it.
  // False when the conversation could not be read.
  const reconcile = useCallback(
    async (about?: string): Promise<boolean> => {
      const fresh = await reload().catch(() => null);
      if (!fresh) return false;
      const notSent = messagesRef.current.some((m) => m.id === about);
      const clean = savedTurnEndedCleanly(fresh.map((m) => persistedToView(m)));
      setFailure((now) => {
        // The answer that was in the way has ended, and the reason with it.
        // A help line stays: nobody has answered that message yet.
        if (!now) return null;
        if (isBusy(now.cause))
          return readHelpLine(now.cause) ? { ...now, over: true } : null;
        if (notSent) return now;
        return clean ? null : { ...now, reloaded: true };
      });
      return true;
    },
    [reload],
  );

  const reattach = useCallback(
    async (opts?: ReattachOptions) => {
      const reply = opts?.reply;
      if (reply)
        setMessages((m) =>
          m.map((msg) => (msg.id === reply ? { ...msg, brokeOff: true } : msg)),
        );
      // P3-D-5b: guard on the ref (not the `streaming` state closure) so a reattach
      // invoked from `send`'s disconnect catch, right after `setStreaming(false)`,
      // before the re-render, sees the current value instead of a stale `true`.
      if (streamingRef.current || abortRef.current) return;
      const jwt = await token();
      let active: {
        message_id: string;
        streaming_status: string;
        content: string;
      } | null = null;
      try {
        const res = await fetch(
          `${API}/v1/conversations/${conversationId}/active-turn`,
          { headers: { Authorization: `Bearer ${jwt}` } },
        );
        // A message was sent meanwhile: this is about the time before it, or about
        // its own turn, which has a reader already.
        if (streamingRef.current) return;
        if (res.status === 404) {
          // No live turn, so the saved conversation is all there is. After a
          // dropped stream the turn may have ended in the gap (R9-333: its tail
          // reply says whether the answer was delivered). On a mount after the
          // Back button the page is an old copy of it (R9-437).
          await reconcile(opts?.about);
          return;
        }
        if (!res.ok) return;
        active = await res.json();
      } catch {
        return; // detection is best-effort; a failure just means "no reattach"
      }
      if (!active) return;
      const asstId = active.message_id;
      turnMessageId.current = asstId;
      // R9-442: the answer that broke off goes on in its own bubble, from the text
      // it already shows.
      if (reply && !messagesRef.current.some((m) => m.id === asstId))
        setMessages((m) =>
          m.map((msg) =>
            msg.id === reply ? { ...msg, id: asstId, savedId: undefined } : msg,
          ),
        );
      // R9-429: a live answer that is not on screen has a question that is not
      // either: another tab's, or the one whose request broke off. The saved
      // conversation has both.
      if (!messagesRef.current.some((m) => m.id === asstId))
        await reload().catch(() => {});

      const ctrl = begin();
      if (!ctrl) return; // a message was sent during the reload
      // Seed: mark the in-progress assistant row (already present from the
      // server-fetched history) as streaming. Its content is the persisted
      // checkpoint; the live tail APPENDS new deltas, and the reconcile on end
      // replaces it with the authoritative final, so a completed turn never shows
      // a gap or a double.
      setMessages((m) => {
        const exists = m.some((msg) => msg.id === asstId);
        const seeded = m.map((msg) =>
          msg.id === asstId ? { ...msg, streaming: true, working: true } : msg,
        );
        return exists
          ? seeded
          : [
              ...seeded,
              {
                id: asstId,
                role: "assistant" as const,
                content: active?.content ?? "",
                tools: [],
                events: [],
                streaming: true,
              },
            ];
      });
      const patch: Patch = (fn) =>
        setMessages((m) => m.map((msg) => (msg.id === asstId ? fn(msg) : msg)));

      try {
        for await (const raw of consumeSSE(
          `${API}/v1/conversations/${conversationId}/active-turn/events`,
          { headers: { Authorization: `Bearer ${jwt}` }, signal: ctrl.signal },
        )) {
          const frame = applyTurnFrame(raw, patch);
          if (frame) {
            // It is about the answer in the way, not about the message that got a
            // help line instead of an answer.
            setFailure((now) =>
              readHelpLine(now?.cause)
                ? { cause: now?.cause, over: true, turnError: frame }
                : { turnError: frame },
            );
            break;
          }
        }
        patch((a) => ({ ...a, streaming: false, working: false }));
        end(ctrl);
        // Reconcile: the persisted final is authoritative (covers the throttled-
        // checkpoint seed boundary). Never resume the raw SSE. Spec P3 (P3-D-5a):
        // `reload` now reconstructs the rich interleaved view via `persistedToView`,
        // so this reconcile PRESERVES tool cards / artifacts instead of flattening
        // the just-tailed turn to text: the must-not-regress guard for the P1
        // reattach reconcile. (R9-333 review: through `reconcile`, which also clears
        // a failure the dropped originating stream assumed, once the turn completed.)
        await reconcile(opts?.about);
      } catch (e) {
        if ((e as Error)?.name === "AbortError") return; // unmount; turn keeps running
        end(ctrl);
        // R9-429: the server may have all of this answer, so Retry reads it first.
        patch((a) => ({
          ...a,
          streaming: false,
          working: false,
          brokeOff: true,
        }));
        // 404 ⇒ the turn finished between detect and tail; reconcile (now rich).
        if (!(await reconcile(opts?.about))) setFailure((now) => now ?? {});
      } finally {
        if (abortRef.current === ctrl) abortRef.current = null;
      }
    },
    [conversationId, token, begin, end, setMessages, reload, reconcile],
  );

  // Keep the ref pointing at the latest `reattach` (closes over current state).
  reattachRef.current = reattach;

  // On mount/return: try to reattach to a live turn (ONCE per conversation —
  // keyed on the id, not on `reattach`, so a `streaming` toggle doesn't re-fire
  // it). On unmount (navigate away): abort the active fetch — the detached server
  // turn keeps running, re-tailable on the next mount. conversationId is the
  // intended trigger (App Router reuses this component across /chat/[id], so the
  // effect must re-fire on id change); the body reads the latest reattach via a
  // ref by design.
  // biome-ignore lint/correctness/useExhaustiveDependencies: see comment above — conversationId is the deliberate re-fire key; reattach is read via ref.
  useEffect(() => {
    // R9-316 / ASK-50: a failed turn's notice belongs to its own conversation;
    // the next one opens without it (and with its Retry back).
    setFailure(null);
    void reattachRef.current().catch(() => {});
    return () => {
      abortRef.current?.abort();
      abortRef.current = null;
      onStreamEnd.current = null;
      stoppingRef.current = false;
      setStopping(false);
    };
  }, [conversationId]);

  // R9-429: a look that found no network is made again once there is one, for an
  // answer that broke off and for a message that may have arrived.
  useEffect(() => {
    const onOnline = () => {
      const shown = messagesRef.current;
      const reply = shown.find((m) => m.brokeOff)?.id;
      const about = shown.find((m) => m.unsent?.maybeSaved !== undefined)?.id;
      if (reply || about)
        void reattachRef.current({ reply, about }).catch(() => {});
    };
    window.addEventListener("online", onOnline);
    return () => window.removeEventListener("online", onOnline);
  }, []);

  /**
   * R9-429: send an unsent message again, with its pictures and documents.
   *
   * After a request that broke off, the saved conversation is read first: the
   * server may have taken the message although its answer never came back, and
   * it is not sent twice.
   */
  const sendAgain = useCallback(
    async (question: ChatMessageView, words: string) => {
      if (streamingRef.current) return;
      if (question.unsent?.edits)
        return editAndRerun(question.unsent.edits, words, question.id);
      setFailure(null);
      if (question.unsent?.maybeSaved !== undefined) {
        const ctrl = begin();
        if (!ctrl) return;
        setMessages((m) =>
          m.map((msg) =>
            msg.id === question.id
              ? { ...msg, content: words, looking: true }
              : msg,
          ),
        );
        const fresh = await reload().catch(() => null);
        if (ctrl.signal.aborted) return;
        end(ctrl);
        stopLooking(question.id);
        if (!fresh) {
          setFailure({});
          return;
        }
      }
      const unsent = messagesRef.current.find(
        (m) => m.id === question.id,
      )?.unsent;
      if (!unsent) {
        // It arrived after all: show its answer, or follow it while it runs.
        await reattachRef.current().catch(() => {});
        return;
      }
      // Its words were changed, and it had arrived as it was.
      if (unsent.edits) return editAndRerun(unsent.edits, words, question.id);
      setMessages((m) => m.filter((msg) => msg.unsent !== unsent));
      await send(
        words,
        question.images as ImageRef[] | undefined,
        question.documents,
        unsent,
      );
    },
    [begin, end, setMessages, stopLooking, reload, send, editAndRerun],
  );

  /**
   * The unsent message that a pressed row belongs to. Also an edit whose turn is over
   * but whose end could not be read (R9-429): the server may have undone it, and has
   * the old question then. It becomes an unsent message, which is looked up first.
   *
   * Null for a Retry on such an edit that has other words waiting under it: those were
   * not pressed, so the conversation is only read. An Edit there adds its own.
   */
  const unsentFor = useCallback(
    (messageId: string, words?: string): ChatMessageView | null | undefined => {
      const shown = messagesRef.current;
      const row = shown.findIndex((m) => m.id === messageId);
      const asked = shown[row]?.role === "assistant" ? row - 1 : row;
      const edit = shown[asked]?.sending && asUnsentEdit(shown[asked]);
      if (!edit || streamingRef.current)
        return unsentQuestion(shown, messageId);
      const others = shown.some((m) => m.id === edit.id);
      if (others && words === undefined) return null;
      const question = others ? { ...edit, id: ownId() } : edit;
      setMessages((m) => [
        ...m.slice(0, asked),
        ...unsentPair(question),
        ...m.slice(asked + 2),
      ]);
      return question;
    },
    [setMessages],
  );

  // What Retry and Edit (with `words`) do: send an unsent message, or run a saved
  // turn again.
  const press = useCallback(
    async (messageId: string, words?: string) => {
      const before = messagesRef.current;
      const question = unsentFor(messageId, words);
      if (question === null) {
        await reattachRef.current().catch(() => {});
        return;
      }
      if (!question) {
        if (words === undefined) await regenerate(messageId);
        else await editAndRerun(messageId, words);
        return;
      }
      const read = await sendAgain(question, words ?? question.content);
      if (read !== false || before.some((m) => m.id === question.id)) return;
      // The server could not be asked about this edit: its answer, or what there is of
      // it, goes back on screen. New words stay under it.
      setMessages((now) => {
        const kept = now.find((m) => m.id === question.id)?.unsent;
        return words === undefined
          ? before
          : [...before, ...now.filter((m) => kept && m.unsent === kept)];
      });
    },
    [unsentFor, sendAgain, regenerate, editAndRerun, setMessages],
  );
  const retry = useCallback((messageId: string) => press(messageId), [press]);
  const edit = useCallback(
    async (messageId: string, newContent: string) => {
      const words = newContent.trim();
      if (words) await press(messageId, words);
    },
    [press],
  );

  // Spec 30 (D-30-2): grant a capability the runtime offered (the rail's accept
  // path). Persisting the grant is what makes the retry effective.
  const grantCapability = useCallback(
    async (toolName: string) => {
      const jwt = await token();
      const client = createApiClient(() => Promise.resolve(jwt));
      await unwrap(
        await client.POST("/v1/personas/{persona_id}/tools", {
          params: { path: { persona_id: personaId } },
          body: { tool_name: toolName },
        }),
      );
    },
    [personaId, token],
  );

  // Spec 30 (D-30-2): answer an in-chat proactive question. The enable option
  // grants the capability then RE-SENDS the message the question belongs to
  // (surface-and-retry), read from the list, so it is there after a refresh too
  // (R9-441). Every other answer is just the next user message.
  const respondToProactive = useCallback(
    async (
      messageId: string,
      answer: string,
      opts: { isAccept: boolean; proposal?: ProactiveProposal },
    ) => {
      const shown = messagesRef.current;
      const asked = shown
        .slice(
          0,
          shown.findIndex((m) => m.id === messageId),
        )
        .reverse()
        .find((m) => m.role === "user");
      setMessages((m) =>
        m.map((msg) =>
          msg.id === messageId ? { ...msg, proactive: undefined } : msg,
        ),
      );
      if (opts.isAccept && opts.proposal?.action === "grant_tool") {
        await grantCapability(opts.proposal.name);
        if (asked)
          await send(
            asked.content,
            asked.images as ImageRef[] | undefined,
            asked.documents,
            // Its words are older than the question above, so they do not answer it.
            {},
          );
        return;
      }
      await send(answer);
    },
    [grantCapability, send, setMessages],
  );

  // R9-333: a delivered-but-unsaved tail reply read back from the saved
  // conversation (a refresh, or a dropped stream's reconcile) shows as if its
  // `turn_unsaved` frame had arrived. A live frame wins; the next turn moves the
  // tail on, which clears it.
  // R9-429: a message that could not be sent has its own reason, not that one.
  const savedFailure =
    failure && !failure.reloaded && !failure.over
      ? null
      : savedTurnError(messages);

  return {
    messages,
    streaming,
    stopping,
    stop,
    error: failure !== null || savedFailure !== null,
    turnError: failure?.turnError ?? savedFailure,
    /** What a refused or broken request threw; `readRefusal` says why. */
    cause: failure?.cause,
    /** Whether the saved conversation was loaded because of the failure. */
    reloaded: failure?.reloaded === true,
    /** The reason is over, and only its help line is left to show. */
    over: failure?.over === true,
    send,
    reload,
    reattach,
    respondToProactive,
    regenerate: retry,
    editAndRerun: edit,
  };
}
