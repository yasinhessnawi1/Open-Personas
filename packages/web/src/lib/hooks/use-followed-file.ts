"use client";

import { useEffect, useState } from "react";
import { useMeEvent } from "@/components/providers/me-events-provider";
import { unwrap } from "@/lib/api/client";
import { useApi } from "@/lib/api/use-api";
import type { ArtifactItem } from "./use-conversation-artifacts";

type Api = ReturnType<typeof useApi>;

/** The head of a file: where its bytes are, and how many. */
interface FileHead {
  ref: string;
  sizeBytes: number;
}

/** The head of the file `ref` is a version of; `null` when there is no such file any more. */
async function headOf(
  api: Api,
  personaId: string,
  conversationId: string,
  ref: string,
): Promise<FileHead | null> {
  const resolved = await api.GET("/v1/personas/{persona_id}/files/resolve", {
    params: {
      path: { persona_id: personaId },
      query: { ref, conversation_id: conversationId },
    },
  });
  if (resolved.response.status === 404) return null;
  const { file } = await unwrap(resolved);
  const detail = await api.GET("/v1/personas/{persona_id}/files/{file_id}", {
    params: { path: { persona_id: personaId, file_id: file.file_id } },
  });
  if (detail.response.status === 404) return null;
  const { head } = await unwrap(detail);
  return { ref: head.workspace_path, sizeBytes: head.size_bytes };
}

/**
 * Whether file `fileId` is the attached document at `ref`. Such a document is edited in
 * place: its ref stays the same and only its bytes change. Every other file gets a new
 * ref with each version.
 */
async function isDocumentAt(
  api: Api,
  personaId: string,
  fileId: string,
  ref: string,
): Promise<boolean> {
  const detail = await api.GET("/v1/personas/{persona_id}/files/{file_id}", {
    params: { path: { persona_id: personaId, file_id: fileId } },
  });
  if (detail.response.status === 404) return false;
  const { file } = await unwrap(detail);
  if (!file.document_ref) return false;
  return ref.startsWith(
    `conversations/${file.conversation_id}/documents/${file.document_ref}.`,
  );
}

export interface FollowedFile {
  /** The file to show, or null when none is chosen or the chosen one was deleted. */
  selected: ArtifactItem | null;
  select: (item: ArtifactItem) => void;
  /** Rises when the bytes behind the selected ref may have changed: load them again. */
  revision: number;
}

/**
 * The file chosen in an open list, followed through its versions (Spec FV0). When the
 * list no longer has the chosen ref, the server is asked where that file is now; until it
 * answers, the version on screen stays. The ids of an event only decide what to ask.
 */
export function useFollowedFile({
  personaId,
  conversationId,
  items,
  open,
}: {
  personaId: string;
  conversationId: string;
  items: ArtifactItem[];
  open: boolean;
}): FollowedFile {
  const api = useApi();
  const [chosen, setChosen] = useState<ArtifactItem | null>(null);
  const [deletedRef, setDeletedRef] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);

  const listed = items.find((i) => i.ref === chosen?.ref) ?? null;
  const unlistedRef = open && chosen && !listed ? chosen.ref : null;

  // Default to the first file once the list lands.
  useEffect(() => {
    if (open && chosen === null && items.length > 0) setChosen(items[0]);
  }, [open, chosen, items]);

  // biome-ignore lint/correctness/useExhaustiveDependencies: a new list asks again
  useEffect(() => {
    if (unlistedRef === null) return;
    let current = true;
    headOf(api, personaId, conversationId, unlistedRef)
      .then((head) => {
        if (!current) return;
        setDeletedRef(head === null ? unlistedRef : null);
        if (head === null || head.ref === unlistedRef) return;
        setChosen(
          (was) => was && { ...was, ref: head.ref, size_bytes: head.sizeBytes },
        );
      })
      .catch(() => {
        // Not answered: the version on screen stays, and the next list asks again.
      });
    return () => {
      current = false;
    };
  }, [api, personaId, conversationId, unlistedRef, items]);

  const reload = () => setRevision((n) => n + 1);

  useMeEvent("file.version", (data) => {
    if (!open || !chosen || data.persona_id !== personaId) return;
    if (typeof data.file_id !== "string") return;
    isDocumentAt(api, personaId, data.file_id, chosen.ref)
      .then((same) => {
        if (same) reload();
      })
      // Not known: loading it once too often is better than showing old text.
      .catch(reload);
  });
  // Events were lost, so any file may have changed.
  useMeEvent("resync", () => {
    if (open) reload();
  });

  const deleted = chosen !== null && chosen.ref === deletedRef;
  return {
    selected: listed ?? (deleted ? null : chosen),
    select: setChosen,
    revision,
  };
}
