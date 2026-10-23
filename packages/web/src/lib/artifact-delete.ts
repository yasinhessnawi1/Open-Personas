/**
 * Spec FV0 (Review B third pass, D-4): the artifact delete sends the conversation the
 * item is listed under. On a path several files share (the same output written in
 * two conversations), the server then deletes that conversation's file, so the other
 * conversation's card for the same bytes keeps opening.
 */

import type { Client } from "openapi-fetch";
import type { paths } from "@/lib/api/schema";

/** The fields of a listed artifact the delete needs. */
export interface DeletableArtifact {
  ref: string;
  metadata?: { conversation_id: string | null } | null;
}

export async function deleteArtifact(
  api: Pick<Client<paths>, "DELETE">,
  personaId: string,
  item: DeletableArtifact,
): Promise<void> {
  const conversationId = item.metadata?.conversation_id ?? undefined;
  await api.DELETE("/v1/personas/{persona_id}/artifacts/{ref}", {
    params: {
      path: { persona_id: personaId, ref: item.ref },
      query: conversationId ? { conversation_id: conversationId } : undefined,
    },
  });
}
