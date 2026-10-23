"use client";

/**
 * Spec FV0 T14 (D-FV0-21, D-FV0-22): headless. A `file.version` event on the live
 * channel (a file got a new version, by the user or the persona, edit or rollback)
 * fires the existing Files-panel refetch, {@link notifyConversationFilesChanged}.
 *
 * Refetch only: the event's ids are not read here, nothing is trusted from it, and no
 * version bytes are cached on the client (Review B). FV1's open editor will consume
 * the ids. Mounted once inside {@link MeEventsProvider}.
 */

import { useMeEvent } from "@/components/providers/me-events-provider";
import { notifyConversationFilesChanged } from "@/lib/hooks/use-conversation-artifacts";

/** The subscriber: one refetch signal per event. */
export function onFileVersion(): void {
  notifyConversationFilesChanged();
}

export function FileVersionRefresh() {
  useMeEvent("file.version", onFileVersion);
  return null;
}
