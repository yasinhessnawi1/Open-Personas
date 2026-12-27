import { act, renderHook, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { useConversationArtifacts } from "./use-conversation-artifacts";

const auth = vi.hoisted(() => ({
  getToken: () => Promise.resolve("test-token"),
}));
vi.mock("@/auth", () => ({ useAuth: () => auth }));

it("ignores a list that a newer one has overtaken", async () => {
  const answers: Array<(ref: string) => Promise<void>> = [];
  globalThis.fetch = vi.fn(
    () =>
      new Promise<Response>((resolve) => {
        answers.push((ref) =>
          act(async () =>
            resolve(
              new Response(
                JSON.stringify({
                  total: 1,
                  limit: 50,
                  offset: 0,
                  items: [{ ref, size_bytes: 1, media_type: "text/plain" }],
                }),
                { headers: { "Content-Type": "application/json" } },
              ),
            ),
          ),
        );
      }),
  ) as unknown as typeof fetch;
  const { result } = renderHook(() => useConversationArtifacts("p1", "c1"));
  await waitFor(() => expect(answers).toHaveLength(1));
  act(() => void result.current.refresh());
  await waitFor(() => expect(answers).toHaveLength(2));

  await answers[1]("files/new/notes.txt");
  await answers[0]("files/old/notes.txt");

  expect(result.current.items.map((i) => i.ref)).toEqual([
    "files/new/notes.txt",
  ]);
  expect(result.current.loading).toBe(false);
});
