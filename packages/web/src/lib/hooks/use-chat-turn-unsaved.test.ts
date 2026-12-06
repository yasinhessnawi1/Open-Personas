import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useChat } from "./use-chat";

/**
 * R9-316 / ASK-50: `useChat` reads the turn's terminal `error` frame.
 *
 * A `turn_unsaved` frame means the answer streamed in full and only saving it
 * failed: the streamed text must stay on screen and the hook must expose the
 * frame so the chat window shows the delivered notice and hides the retry. A
 * `turn_failed` frame keeps today's behaviour. Send, regenerate, edit and a
 * reattached live turn all read it; the next turn and a conversation switch
 * clear it.
 */

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-jwt-token") }),
}));

const UNSAVED_MESSAGE =
  "The answer above was delivered, but it could not be saved to this conversation, so there is no need to send it again.";

function sse(frames: string[]): Response {
  return new Response(
    new ReadableStream({
      start(c) {
        c.enqueue(new TextEncoder().encode(frames.join("")));
        c.close();
      },
    }),
    { status: 200, headers: { "Content-Type": "text/event-stream" } },
  );
}

function chunkFrame(delta: string): string {
  return `event: chunk\ndata: ${JSON.stringify({ delta, is_final: false })}\n\n`;
}

function errorFrame(payload: Record<string, unknown>): string {
  return `event: error\ndata: ${JSON.stringify(payload)}\n\n`;
}

const DONE = `event: done\ndata: ${JSON.stringify({ tier: "mid", usage: {}, format_hints: {} })}\n\n`;

function json(obj: unknown, status = 200): Response {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const UNSAVED_FRAME = errorFrame({
  error: "turn_unsaved",
  message: UNSAVED_MESSAGE,
  user_facing: true,
});

interface Routes {
  /** Streams for POST .../messages, in order. */
  messages?: string[][];
  /** Streams for POST .../messages/{id}/regenerate, in order. */
  regenerate?: string[][];
  /** Streams for PATCH .../messages/{id}/edit, in order. */
  edit?: string[][];
  /** The live tail a mount-time reattach finds; absent means no live turn. */
  activeTurnEvents?: string[];
}

/**
 * Routes every fetch by URL (the shape of `use-chat-regenerate-edit.test.ts`):
 * each turn endpoint answers with its queued streams, `GET .../active-turn` finds
 * a live turn only when `activeTurnEvents` is given, and the reload GET returns a
 * fixed two-message conversation (`u1` then `m1`).
 */
function installFetch(routes: Routes): () => void {
  const original = globalThis.fetch;
  const messagesQueue = [...(routes.messages ?? [])];
  const regenerateQueue = [...(routes.regenerate ?? [])];
  const editQueue = [...(routes.edit ?? [])];
  globalThis.fetch = vi.fn(
    async (url: string | URL | Request, init?: RequestInit) => {
      const u = url instanceof Request ? url.url : url.toString();
      if (u.endsWith("/active-turn")) {
        return routes.activeTurnEvents
          ? json({
              message_id: "m1",
              streaming_status: "running",
              content: "",
              stream_events: [],
            })
          : json({ error: "turn_not_active" }, 404);
      }
      if (u.endsWith("/active-turn/events")) {
        return sse(routes.activeTurnEvents ?? []);
      }
      if (u.endsWith("/regenerate")) return sse(regenerateQueue.shift() ?? []);
      if (u.endsWith("/edit")) return sse(editQueue.shift() ?? []);
      if (init?.method === "POST" && u.endsWith("/messages")) {
        return sse(messagesQueue.shift() ?? []);
      }
      if (/\/v1\/conversations\/[^/]+$/.test(u)) {
        return json({
          id: "conv_1",
          persona_id: "p",
          title: "t",
          messages: [
            { id: "u1", role: "user", content: "hello" },
            { id: "m1", role: "assistant", content: "the whole answer" },
          ],
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        });
      }
      return json({}, 404);
    },
  ) as unknown as typeof fetch;
  return () => {
    globalThis.fetch = original;
  };
}

const initial = [
  { id: "u1" as string, role: "user" as const, content: "hello" },
  {
    id: "m1" as string,
    role: "assistant" as const,
    content: "the whole answer",
  },
];

describe("useChat: the turn_unsaved error frame", () => {
  let restore: () => void = () => {};
  afterEach(() => restore());

  it("keeps the streamed answer and exposes the delivered frame", async () => {
    restore = installFetch({
      messages: [
        [chunkFrame("the whole "), chunkFrame("answer"), UNSAVED_FRAME],
      ],
    });
    const { result } = renderHook(() => useChat("conv_1", [], "persona_1"));
    await act(async () => {
      await result.current.send("hello");
    });

    await waitFor(() => expect(result.current.streaming).toBe(false));
    expect(result.current.error).toBe(true);
    expect(result.current.turnError).toEqual({
      code: "turn_unsaved",
      message: UNSAVED_MESSAGE,
      userFacing: true,
    });
    const reply = result.current.messages.at(-1);
    expect(reply?.role).toBe("assistant");
    expect(reply?.content).toBe("the whole answer");
    expect(reply?.streaming).toBe(false);
  });

  it("an ordinary failure frame stays an ordinary failure", async () => {
    restore = installFetch({
      messages: [
        [
          chunkFrame("partial"),
          errorFrame({
            error: "turn_failed",
            message: "boom",
            user_facing: false,
          }),
        ],
      ],
    });
    const { result } = renderHook(() => useChat("conv_1", [], "persona_1"));
    await act(async () => {
      await result.current.send("hello");
    });

    expect(result.current.error).toBe(true);
    expect(result.current.turnError?.code).toBe("turn_failed");
  });

  it("the next send clears the delivered frame", async () => {
    restore = installFetch({
      messages: [
        [chunkFrame("answer"), UNSAVED_FRAME],
        [chunkFrame("next"), DONE],
      ],
    });
    const { result } = renderHook(() => useChat("conv_1", [], "persona_1"));
    await act(async () => {
      await result.current.send("hello");
    });
    expect(result.current.turnError?.code).toBe("turn_unsaved");

    await act(async () => {
      await result.current.send("something new");
    });
    expect(result.current.error).toBe(false);
    expect(result.current.turnError).toBeNull();
  });

  it("regenerate sets the delivered frame from its own stream", async () => {
    restore = installFetch({
      regenerate: [[chunkFrame("a new answer"), UNSAVED_FRAME]],
    });
    const { result } = renderHook(() => useChat("conv_1", initial, "p"));
    await act(async () => {
      await result.current.regenerate("m1");
    });

    expect(result.current.error).toBe(true);
    expect(result.current.turnError?.code).toBe("turn_unsaved");
    expect(result.current.turnError?.message).toBe(UNSAVED_MESSAGE);
  });

  it("editAndRerun sets the delivered frame from its own stream", async () => {
    restore = installFetch({
      edit: [[chunkFrame("an edited answer"), UNSAVED_FRAME]],
    });
    const { result } = renderHook(() => useChat("conv_1", initial, "p"));
    await act(async () => {
      await result.current.editAndRerun("u1", "hello again");
    });

    expect(result.current.error).toBe(true);
    expect(result.current.turnError?.code).toBe("turn_unsaved");
  });

  it("a reattached live turn sets the delivered frame", async () => {
    restore = installFetch({
      activeTurnEvents: [chunkFrame("the rest"), UNSAVED_FRAME],
    });
    const { result } = renderHook(() => useChat("conv_1", initial, "p"));

    await waitFor(() =>
      expect(result.current.turnError?.code).toBe("turn_unsaved"),
    );
    expect(result.current.error).toBe(true);
    await waitFor(() => expect(result.current.streaming).toBe(false));
  });

  it("regenerate clears a previous delivered frame when it starts", async () => {
    restore = installFetch({
      messages: [[chunkFrame("answer"), UNSAVED_FRAME]],
      regenerate: [[chunkFrame("a new answer"), DONE]],
    });
    const { result } = renderHook(() => useChat("conv_1", initial, "p"));
    await act(async () => {
      await result.current.send("hello");
    });
    expect(result.current.turnError?.code).toBe("turn_unsaved");

    await act(async () => {
      await result.current.regenerate("m1");
    });
    expect(result.current.error).toBe(false);
    expect(result.current.turnError).toBeNull();
  });

  it("editAndRerun clears a previous delivered frame when it starts", async () => {
    restore = installFetch({
      messages: [[chunkFrame("answer"), UNSAVED_FRAME]],
      edit: [[chunkFrame("an edited answer"), DONE]],
    });
    const { result } = renderHook(() => useChat("conv_1", initial, "p"));
    await act(async () => {
      await result.current.send("hello");
    });
    expect(result.current.turnError?.code).toBe("turn_unsaved");

    await act(async () => {
      await result.current.editAndRerun("u1", "hello again");
    });
    expect(result.current.error).toBe(false);
    expect(result.current.turnError).toBeNull();
  });

  it("switching conversation clears the delivered frame", async () => {
    restore = installFetch({
      messages: [[chunkFrame("answer"), UNSAVED_FRAME]],
    });
    const { result, rerender } = renderHook(
      ({ id }: { id: string }) => useChat(id, [], "p"),
      { initialProps: { id: "conv_1" } },
    );
    await act(async () => {
      await result.current.send("hello");
    });
    expect(result.current.turnError?.code).toBe("turn_unsaved");

    rerender({ id: "conv_2" });
    await waitFor(() => expect(result.current.turnError).toBeNull());
    expect(result.current.error).toBe(false);
  });
});
