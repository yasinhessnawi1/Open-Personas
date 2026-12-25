import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatMessageView } from "@/components/chat/message-element";
import { useChat } from "./use-chat";

/**
 * R9-405: every message says which message of the persona was the last on the page, so a yes
 * counts only for a question the person has seen.
 */

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-jwt") }),
}));

const QUESTION: ChatMessageView = {
  id: "msg_question",
  role: "assistant",
  content: "I'd like to send the email to Kari.",
};

const ASKED_AGAIN =
  'event: chunk\ndata: {"delta":"Just to be sure","is_final":false}\n\n' +
  'event: done\ndata: {"kind":"approval_resolved","outcome":"clarify","executed":false,' +
  '"note":"clarified","status":"pending","message_id":"msg_asked_again"}\n\n';

describe("useChat: the last message on the page", () => {
  const original = globalThis.fetch;
  let bodies: Record<string, unknown>[];

  beforeEach(() => {
    bodies = [];
    globalThis.fetch = vi.fn(async (url, init) => {
      if (init?.method !== "POST" || !String(url).includes("/messages")) {
        return new Response("{}", { status: 404 });
      }
      bodies.push(JSON.parse(String(init.body)));
      return new Response(
        new ReadableStream<Uint8Array>({
          start(c) {
            c.enqueue(new TextEncoder().encode(ASKED_AGAIN));
            c.close();
          },
        }),
        { status: 200, headers: { "Content-Type": "text/event-stream" } },
      );
    }) as unknown as typeof fetch;
  });

  afterEach(() => {
    globalThis.fetch = original;
  });

  it("names the question it shows, then the question asked back", async () => {
    const { result } = renderHook(() =>
      useChat("conv_1", [QUESTION], "persona_1"),
    );

    await act(() => result.current.send("ok"));
    await waitFor(() => expect(result.current.streaming).toBe(false));
    await act(() => result.current.send("yes"));

    expect(bodies).toEqual([
      { content: "ok", last_message_id: "msg_question" },
      { content: "yes", last_message_id: "msg_asked_again" },
    ]);
  });

  it("names none in a chat where the persona has said nothing", async () => {
    const { result } = renderHook(() => useChat("conv_1", [], "persona_1"));

    await act(() => result.current.send("hello"));

    expect(bodies).toEqual([{ content: "hello" }]);
  });
});
