import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useChat } from "./use-chat";

/**
 * R9-316 / ASK-50: `useChat` reads the turn's terminal `error` frame.
 *
 * A `turn_unsaved` frame means the answer streamed in full and only saving it
 * failed: the streamed text must stay on screen and the hook must expose the
 * frame so the chat window shows the delivered notice and hides the retry. A
 * `turn_failed` frame keeps today's behaviour. The next send clears it.
 */

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-jwt-token") }),
}));

const UNSAVED_MESSAGE =
  "Your answer above was delivered, but it could not be saved to this conversation. You were charged once for it, so there is no need to send it again.";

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

/** POST …/messages answers with the queued streams in order; active-turn is 404. */
function installFetch(streams: string[][]): () => void {
  const original = globalThis.fetch;
  const queue = [...streams];
  globalThis.fetch = vi.fn(
    async (url: string | URL | Request, init?: RequestInit) => {
      const u = url instanceof Request ? url.url : url.toString();
      if (u.endsWith("/active-turn"))
        return new Response(null, { status: 404 });
      if (init?.method === "POST" && u.includes("/messages")) {
        return sse(queue.shift() ?? []);
      }
      return new Response(null, { status: 404 });
    },
  ) as unknown as typeof fetch;
  return () => {
    globalThis.fetch = original;
  };
}

describe("useChat: the turn_unsaved error frame", () => {
  let restore: () => void = () => {};
  afterEach(() => restore());

  it("keeps the streamed answer and exposes the delivered frame", async () => {
    restore = installFetch([
      [
        chunkFrame("the whole "),
        chunkFrame("answer"),
        errorFrame({
          error: "turn_unsaved",
          message: UNSAVED_MESSAGE,
          user_facing: true,
        }),
      ],
    ]);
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
    restore = installFetch([
      [
        chunkFrame("partial"),
        errorFrame({
          error: "turn_failed",
          message: "boom",
          user_facing: false,
        }),
      ],
    ]);
    const { result } = renderHook(() => useChat("conv_1", [], "persona_1"));
    await act(async () => {
      await result.current.send("hello");
    });

    expect(result.current.error).toBe(true);
    expect(result.current.turnError?.code).toBe("turn_failed");
  });

  it("the next send clears the delivered frame", async () => {
    restore = installFetch([
      [
        chunkFrame("answer"),
        errorFrame({
          error: "turn_unsaved",
          message: UNSAVED_MESSAGE,
          user_facing: true,
        }),
      ],
      [chunkFrame("next"), DONE],
    ]);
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
});
