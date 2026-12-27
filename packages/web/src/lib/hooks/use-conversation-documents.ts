"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useAuth } from "@/auth";
import { useMeEvent } from "@/components/providers/me-events-provider";
import { ApiError, createApiClient, unwrap } from "@/lib/api/client";
import type { DocumentRef } from "@/lib/upload";

const TEMPLATE = process.env.NEXT_PUBLIC_CLERK_JWT_TEMPLATE;

/**
 * F3 (T12) — conversation document list state.
 *
 * Reads via `GET /v1/conversations/:id/documents` (Spec 14 T18); exposes
 * optimistic append/remove handlers so T13 + T14 can refresh the panel
 * without a server round-trip. Conversation-scoped — distinct lifecycle
 * from `useChat`'s message-scoped state (D-F3-X-cap-attached-state-on-
 * conversation-switch ensures both reset on conversationId change).
 *
 * Mirrors `useChat`'s plain useState + fetch pattern (the Phase 1 D-09-5
 * note about TanStack Query never landed as a dep). One refresh path,
 * one optimistic path; the panel re-renders on every state change.
 */
export interface ConversationDocumentsState {
  documents: DocumentRef[];
  loading: boolean;
  error: Error | null;
  /** Replace the list with the server's view (call after a successful upload). */
  refresh: () => Promise<void>;
  /** Append a newly-uploaded ref optimistically (server confirms on next refresh). */
  addOptimistic: (ref: DocumentRef) => void;
  /** Drop a ref from the list optimistically (e.g. on remove click before server returns). */
  removeOptimistic: (docRef: string) => void;
}

export function useConversationDocuments(
  conversationId: string,
): ConversationDocumentsState {
  const { getToken } = useAuth();
  const [documents, setDocuments] = useState<DocumentRef[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<Error | null>(null);

  const token = useCallback(
    () => getToken(TEMPLATE ? { template: TEMPLATE } : undefined),
    [getToken],
  );

  // Only the newest request's answer counts, and `since` is what was added and removed
  // here after it was sent, which that answer may not know of yet.
  const newest = useRef(0);
  const since = useRef({
    added: [] as DocumentRef[],
    removed: new Set<string>(),
  });

  const refresh = useCallback(async () => {
    newest.current += 1;
    const asked = newest.current;
    since.current = { added: [], removed: new Set() };
    setLoading(true);
    setError(null);
    try {
      const jwt = await token();
      const client = createApiClient(() => Promise.resolve(jwt));
      const refs = await unwrap(
        await client.GET("/v1/conversations/{conversation_id}/documents", {
          params: { path: { conversation_id: conversationId } },
        }),
      );
      if (asked !== newest.current) return;
      const { added, removed } = since.current;
      setDocuments([
        ...refs.filter((d) => !removed.has(d.doc_ref)),
        ...added.filter((a) => !refs.some((d) => d.doc_ref === a.doc_ref)),
      ]);
    } catch (e) {
      if (asked !== newest.current) return;
      // Surface ApiError so the panel can show retry; otherwise log and
      // leave the list empty (avoid breaking the chat surface on transient
      // network errors).
      setError(
        e instanceof Error
          ? e
          : new Error(e instanceof ApiError ? e.message : String(e)),
      );
    } finally {
      if (asked === newest.current) setLoading(false);
    }
  }, [conversationId, token]);

  // Another conversation starts empty, not with the documents of the one before.
  // biome-ignore lint/correctness/useExhaustiveDependencies: on conversation switch only
  useEffect(() => {
    setDocuments((prev) => (prev.length === 0 ? prev : []));
  }, [conversationId]);

  // Fetch on mount + on conversationId change (the sole dep, per
  // D-F3-X-cap-attached-state-on-conversation-switch).
  useEffect(() => {
    void refresh();
  }, [refresh]);

  // D-FV0-31: the background document index publishes `sidebar.changed`
  // (reason=document.indexed) when a document's index finishes, so a chip that
  // read "Indexing…" updates without reopening the conversation.
  useMeEvent("sidebar.changed", () => void refresh());
  // An edited document keeps its place here, and its text is indexed again.
  useMeEvent("file.version", () => void refresh());
  // The channel lost events, and one of those may be among them.
  useMeEvent("resync", () => void refresh());

  const addOptimistic = useCallback((ref: DocumentRef) => {
    since.current = {
      added: [...since.current.added, ref],
      removed: since.current.removed,
    };
    setDocuments((prev) =>
      prev.some((d) => d.doc_ref === ref.doc_ref) ? prev : [...prev, ref],
    );
  }, []);

  const removeOptimistic = useCallback((docRef: string) => {
    since.current = {
      added: since.current.added.filter((d) => d.doc_ref !== docRef),
      removed: new Set([...since.current.removed, docRef]),
    };
    setDocuments((prev) => prev.filter((d) => d.doc_ref !== docRef));
  }, []);

  return {
    documents,
    loading,
    error,
    refresh,
    addOptimistic,
    removeOptimistic,
  };
}
