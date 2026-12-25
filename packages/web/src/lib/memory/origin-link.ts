import type { MemoryNodeDetail } from "@/lib/api";

/** Which page a memory's source opens at; the panel picks the label and icon from it. */
export type OriginLinkKind = "conversation" | "run" | "task";

export interface OriginLink {
  kind: OriginLinkKind;
  href: string;
}

type Origin = Pick<
  MemoryNodeDetail["origin"],
  "interaction_id" | "interaction_kind" | "conversation_id"
>;

/**
 * Where a memory's "trace it back" link goes, or `null` when its source has no page (R9-328).
 *
 * A conversation opens by `conversation_id`, never by `interaction_id` (R-K5-OPEN-CONV: the API
 * sets it only for a conversation). A run opens its run viewer and a task leg its task, both by
 * `interaction_id`, which the API names with `interaction_kind`: the run worker binds the run id
 * and a task leg binds the task id. Any other kind, or a kind with no id, links nowhere. Both
 * pages read their record owner-scoped (RLS), so a link can never open someone else's.
 */
export function originLink(origin: Origin): OriginLink | null {
  if (origin.conversation_id) {
    return {
      kind: "conversation",
      href: `/chat/${encodeURIComponent(origin.conversation_id)}`,
    };
  }
  const id = origin.interaction_id;
  if (!id) return null;
  if (origin.interaction_kind === "agentic_run") {
    return { kind: "run", href: `/runs/${encodeURIComponent(id)}` };
  }
  if (origin.interaction_kind === "task") {
    return { kind: "task", href: `/activity/tasks/${encodeURIComponent(id)}` };
  }
  return null;
}
