/**
 * R9-328: the routing table behind the Memory panel's "trace it back" link.
 *
 * A conversation opens by `conversation_id`, a run and a task leg by
 * `interaction_id` and `interaction_kind`, and anything else links nowhere.
 */
import { describe, expect, it } from "vitest";
import { originLink } from "./origin-link";

type Origin = Parameters<typeof originLink>[0];

function origin(o: Partial<Origin>): Origin {
  return {
    interaction_id: null,
    interaction_kind: null,
    conversation_id: null,
    ...o,
  };
}

describe("originLink", () => {
  it("a conversation opens /chat/{conversation_id}", () => {
    expect(
      originLink(
        origin({
          interaction_id: "conv-1",
          interaction_kind: "conversation",
          conversation_id: "conv-1",
        }),
      ),
    ).toEqual({ kind: "conversation", href: "/chat/conv-1" });
  });

  it("a conversation links by conversation_id, not interaction_id", () => {
    expect(
      originLink(
        origin({
          interaction_id: "interaction-9",
          interaction_kind: "conversation",
          conversation_id: "conv-2",
        }),
      ),
    ).toEqual({ kind: "conversation", href: "/chat/conv-2" });
  });

  it("a legacy entry with no kind but a conversation_id opens /chat", () => {
    expect(
      originLink(
        origin({ interaction_id: "conv-3", conversation_id: "conv-3" }),
      ),
    ).toEqual({ kind: "conversation", href: "/chat/conv-3" });
  });

  it("an agentic_run opens /runs/{interaction_id}", () => {
    expect(
      originLink(
        origin({ interaction_id: "run-1", interaction_kind: "agentic_run" }),
      ),
    ).toEqual({ kind: "run", href: "/runs/run-1" });
  });

  it("a task leg opens /activity/tasks/{interaction_id}", () => {
    expect(
      originLink(
        origin({ interaction_id: "task-9", interaction_kind: "task" }),
      ),
    ).toEqual({ kind: "task", href: "/activity/tasks/task-9" });
  });

  it.each([
    ["voice", origin({ interaction_id: "v-1", interaction_kind: "voice" })],
    [
      "an unknown kind",
      origin({ interaction_id: "x-1", interaction_kind: "something_new" }),
    ],
    [
      "a legacy entry with no kind and no conversation_id",
      origin({ interaction_id: "x-2" }),
    ],
    ["a run with no id", origin({ interaction_kind: "agentic_run" })],
    ["a task with no id", origin({ interaction_kind: "task" })],
    [
      "a run with an empty id",
      origin({ interaction_id: "", interaction_kind: "agentic_run" }),
    ],
    ["no source at all", origin({})],
  ])("%s links nowhere", (_label, o) => {
    expect(originLink(o)).toBeNull();
  });

  it("encodes every id as one path segment", () => {
    expect(
      originLink(
        origin({
          interaction_id: "run/../x?y",
          interaction_kind: "agentic_run",
        }),
      )?.href,
    ).toBe("/runs/run%2F..%2Fx%3Fy");
    expect(
      originLink(origin({ interaction_id: "t#1 2", interaction_kind: "task" }))
        ?.href,
    ).toBe("/activity/tasks/t%231%202");
    expect(originLink(origin({ conversation_id: "c/1?x" }))?.href).toBe(
      "/chat/c%2F1%3Fx",
    );
  });
});
