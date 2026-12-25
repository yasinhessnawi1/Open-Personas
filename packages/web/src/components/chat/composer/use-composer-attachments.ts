"use client";

import { useTranslations } from "next-intl";
import { useCallback, useEffect, useRef, useState } from "react";
import { useAuth } from "@/auth";
import { useNotify } from "@/components/providers/notification-provider";
import type { TokenGetter } from "@/lib/api/client";
import { notifyConversationFilesChanged } from "@/lib/hooks/use-conversation-artifacts";
import { useOneAtATime } from "@/lib/hooks/use-one-at-a-time";
import { type DocumentRef, uploadDocument, uploadImage } from "@/lib/upload";
import type { ImageAttachment } from "./attach-state";
import { uploadErrorMessage } from "./upload-error";

const TEMPLATE = process.env.NEXT_PUBLIC_CLERK_JWT_TEMPLATE;

/** How long the server may read a sent document before the toast says that it does. */
const READING_NOTICE_MS = 3000;

/**
 * F3 (T13 + T14) — composer attachment orchestration.
 *
 * Owns the IMAGE-attached state slice + the upload orchestration for
 * BOTH images and documents. Documents themselves live in
 * `useConversationDocuments` (conversation-scoped); this hook calls
 * `addDocument` / `removeDocument` callbacks the parent threads through
 * from the panel state.
 *
 * **Conversation-switch invariant (D-F3-X-cap-attached-state-on-
 * conversation-switch):** image attachments reset when `conversationId`
 * changes. The dep array on the reset effect is literally
 * `[conversationId]` — NOT `[conversationId, personaId]` and NOT
 * `[conversationId, capabilities]`. Image attachments are message-
 * scoped and have NO meaning across conversations; clearing them is
 * the correct behaviour.
 *
 * **Partial-upload failure (D-F3-X-partial-upload-failure-shape):**
 * Each image attachment carries its own state; `attachmentsBlockSend`
 * (from attach-state.ts) reads them and the parent disables send while
 * any image is `uploading` or `error`. `retryImage` re-runs the upload
 * with the original `File` retained on the attachment state.
 */
export interface ComposerAttachmentsState {
  attachedImages: ImageAttachment[];
  /** Add an image attachment and kick off the upload (returns the assigned id). */
  attachImage: (file: File) => string;
  /** Re-upload a failed image attachment (D-F3-X-partial-upload-failure-shape). */
  retryImage: (id: string) => void;
  /** Remove an image attachment (aborts any in-flight upload). */
  removeImage: (id: string) => void;
  /** Clear ALL image attachments (called after successful send). */
  clearImages: () => void;
  /**
   * Upload a document, after the ones given before it; on success appends to the
   * conversation panel.
   */
  uploadDocumentFile: (file: File) => Promise<void>;
}

export interface ComposerAttachmentsOptions {
  conversationId: string;
  personaId: string;
  /** Conversation panel append (from `useConversationDocuments.addOptimistic`). */
  onDocumentAttached: (ref: DocumentRef) => void;
  /** Error surface for documents. Receives the sentence that the toast shows. */
  onDocumentError: (detail: string) => void;
}

function makeId(): string {
  // crypto.randomUUID() is in jsdom + all modern browsers; fall back to a
  // monotonic counter would add stale-dependency risk for tests, so use
  // the API directly.
  return crypto.randomUUID();
}

export function useComposerAttachments(
  options: ComposerAttachmentsOptions,
): ComposerAttachmentsState {
  const { conversationId, personaId, onDocumentAttached, onDocumentError } =
    options;
  const { getToken } = useAuth();
  const { notify, notifyLoading } = useNotify();
  const t = useTranslations("chat.composer");
  const [attachedImages, setAttachedImages] = useState<ImageAttachment[]>([]);

  // SOLE dependency = conversationId (D-F3-X-cap-attached-state-on-conversation-switch).
  // Do NOT add personaId / capabilities to this array — see decisions.md.
  // biome-ignore lint/correctness/useExhaustiveDependencies: invariant locked
  useEffect(() => {
    setAttachedImages([]);
  }, [conversationId]);

  const token: TokenGetter = useCallback(
    () => getToken(TEMPLATE ? { template: TEMPLATE } : undefined),
    [getToken],
  );

  const patch = useCallback(
    (id: string, fn: (a: ImageAttachment) => ImageAttachment) => {
      setAttachedImages((prev) => prev.map((a) => (a.id === id ? fn(a) : a)));
    },
    [],
  );

  const startUpload = useCallback(
    async (id: string, file: File) => {
      patch(id, () => ({
        kind: "image",
        id,
        file,
        state: "uploading",
        progress: null,
      }));
      try {
        const response = await uploadImage(
          personaId,
          file,
          {
            getToken: token,
            onProgress: (fraction) => {
              patch(id, (a) =>
                a.state === "uploading" ? { ...a, progress: fraction } : a,
              );
            },
          },
          // Spec 35: scope the artifact to this conversation so it shows in the
          // conversation's Files viewer (not just persona-scoped).
          conversationId,
        );
        patch(id, () => ({
          kind: "image",
          id,
          file,
          state: "success",
          workspacePath: response.workspace_path,
          mediaType: response.media_type,
        }));
        // Spec 35: a freshly-uploaded image is a conversation artifact — keep
        // the header Files viewer's list + badge in sync (mirrors documents).
        notifyConversationFilesChanged();
      } catch (e) {
        patch(id, () => ({
          kind: "image",
          id,
          file,
          state: "error",
          reason: "server_rejected",
          detail: uploadErrorMessage(e, file, t),
        }));
      }
    },
    [personaId, token, patch, conversationId, t],
  );

  const attachImage = useCallback(
    (file: File): string => {
      const id = makeId();
      setAttachedImages((prev) => [
        ...prev,
        { kind: "image", id, file, state: "pending" },
      ]);
      void startUpload(id, file);
      return id;
    },
    [startUpload],
  );

  const retryImage = useCallback(
    (id: string) => {
      const target = attachedImages.find((a) => a.id === id);
      if (!target) return;
      void startUpload(id, target.file);
    },
    [attachedImages, startUpload],
  );

  const removeImage = useCallback((id: string) => {
    setAttachedImages((prev) => prev.filter((a) => a.id !== id));
  }, []);

  const clearImages = useCallback(() => {
    setAttachedImages([]);
  }, []);

  const oneAtATime = useOneAtATime();
  // The documents that wait or are being uploaded.
  const unfinished = useRef(0);

  const uploadDocumentFile = useCallback(
    async (file: File) => {
      // R9-051 — a document upload is a direct request (unlike images, which
      // already show an inline spinner + progress chip via `attachedImages`,
      // documents have NO composer-local state at all: nothing renders until
      // the promise settles, which reads as dead during the upload). Reuse
      // R9-050's id-addressable toast primitive: start a persistent loading
      // toast now, swap the SAME toast to success/error once the POST
      // resolves — no polling needed, this isn't a durable background job.
      const filename = file.name;
      const waits = unfinished.current > 0;
      unfinished.current += 1;
      const toastId = notifyLoading(
        waits
          ? t("attach.feedback.documentWaiting", { filename })
          : t("attach.feedback.documentUploading", { filename }),
      );
      await oneAtATime(async () => {
        if (waits) {
          notifyLoading(t("attach.feedback.documentUploading", { filename }), {
            id: toastId,
          });
        }
        let notice: ReturnType<typeof setTimeout> | undefined;
        try {
          const ref = await uploadDocument(personaId, conversationId, file, {
            getToken: token,
            onProgress: (fraction) => {
              // All of it is sent: from here on the server reads it.
              if (fraction !== 1) return;
              notice ??= setTimeout(
                () =>
                  notifyLoading(
                    t("attach.feedback.documentReading", { filename }),
                    { id: toastId },
                  ),
                READING_NOTICE_MS,
              );
            },
          });
          clearTimeout(notice);
          notify({
            level: "success",
            title: t("attach.feedback.documentAttached", {
              filename: ref.filename,
            }),
            id: toastId,
          });
          onDocumentAttached(ref);
        } catch (e) {
          clearTimeout(notice);
          const detail = uploadErrorMessage(e, file, t);
          notify({ level: "error", title: detail, id: toastId });
          onDocumentError(detail);
        } finally {
          unfinished.current -= 1;
        }
      });
    },
    [
      personaId,
      conversationId,
      token,
      onDocumentAttached,
      onDocumentError,
      notify,
      notifyLoading,
      oneAtATime,
      t,
    ],
  );

  return {
    attachedImages,
    attachImage,
    retryImage,
    removeImage,
    clearImages,
    uploadDocumentFile,
  };
}
