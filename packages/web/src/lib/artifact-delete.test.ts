/**
 * Spec FV0 (Review B third pass, D-4): the artifact delete sends the conversation the
 * item is listed under, and nothing when it is listed under none.
 */

import { describe, expect, it, vi } from "vitest";
import { deleteArtifact } from "@/lib/artifact-delete";

/** What the client gives for an answer without a body. */
function answer(status: number, error?: unknown) {
  return { error, response: new Response(null, { status }) };
}

describe("deleteArtifact", () => {
  it("sends the listed conversation", async () => {
    const DELETE = vi.fn().mockResolvedValue(answer(204));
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
    const DELETE = vi.fn().mockResolvedValue(answer(204));
    await deleteArtifact({ DELETE } as never, "p1", {
      ref: "uploads/abc.md",
      metadata: null,
    });
    expect(DELETE.mock.calls[0][1].params.query).toBeUndefined();
  });

  it("says whether there was anything left to delete", async () => {
    const run = (status: number, error?: unknown) =>
      deleteArtifact(
        { DELETE: vi.fn().mockResolvedValue(answer(status, error)) } as never,
        "p1",
        { ref: "uploads/abc.md" },
      );
    await expect(run(204)).resolves.toBe(true);
    await expect(run(404, { error: "not_found" })).resolves.toBe(false);
    await expect(run(409, { error: "file_managed" })).rejects.toThrow();
  });
});
