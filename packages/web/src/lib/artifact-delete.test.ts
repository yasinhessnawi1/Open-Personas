/**
 * Spec FV0 (Review B third pass, D-4): the artifact delete sends the conversation the
 * item is listed under, and nothing when it is listed under none.
 */

import { describe, expect, it, vi } from "vitest";
import { deleteArtifact } from "@/lib/artifact-delete";

describe("deleteArtifact", () => {
  it("sends the listed conversation", async () => {
    const DELETE = vi.fn().mockResolvedValue({});
    await deleteArtifact({ DELETE } as never, "p1", {
      ref: "uploads/abc.md",
      metadata: { conversation_id: "conv_a" },
    });
    expect(DELETE).toHaveBeenCalledOnce();
    expect(DELETE).toHaveBeenCalledWith(
      "/v1/personas/{persona_id}/artifacts/{ref}",
      {
        params: {
          path: { persona_id: "p1", ref: "uploads/abc.md" },
          query: { conversation_id: "conv_a" },
        },
      },
    );
  });

  it("sends no conversation for an item listed under none", async () => {
    const DELETE = vi.fn().mockResolvedValue({});
    await deleteArtifact({ DELETE } as never, "p1", {
      ref: "uploads/abc.md",
      metadata: null,
    });
    expect(DELETE.mock.calls[0][1].params.query).toBeUndefined();
  });
});
