import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { persistedToView } from "@/lib/chat/reduce-chat-event";
import { useChat } from "./use-chat";

/**
 * R9-333: the delivered notice survives a refresh and a dropped stream.
 *
 * R9-316 / ASK-50 shows "the answer above was delivered" and hides Retry when a
 * charged turn ends on a `turn_unsaved` frame. A client that misses the frame
 * reads the saved reply instead: its saved log ends with a `turn_outcome`
 * entry. After a refresh the hook starts from that saved reply; after the
 * stream drops just before the frame, the reattach finds no live turn and
 * reconciles from the saved conversation. Either way the hook exposes the
 * delivered failure, so the window shows the notice and no Retry.
 */

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-jwt-token") }),
}));

function chunkFrame(delta: string): string {
  return `event: chunk\ndata: ${JSON.stringify({ delta, is_final: false })}\n\n`;
}

const DONE = `event: done\ndata: ${JSON.stringify({ tier: "mid", usage: {}, format_hints: {} })}\n\n`;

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

/** A stream that delivers `frames` and then drops (the connection is lost). */
function droppedSse(frames: string[]): Response {
  return new Response(
    new ReadableStream({
      start(c) {
        c.enqueue(new TextEncoder().encode(frames.join("")));
        c.error(new TypeError("network connection lost"));
      },
    }),
    { status: 200, headers: { "Content-Type": "text/event-stream" } },
  );
}

/** A stream that stays open (the turn is still streaming). */
function openSse(): Response {
  return new Response(
    new ReadableStream({
      start(c) {
        c.enqueue(new TextEncoder().encode(chunkFrame("a new ")));
      },
    }),
    { status: 200, headers: { "Content-Type": "text/event-stream" } },
  );
}

function json(obj: unknown, status = 200): Response {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const DELIVERED_EVENTS = [
  { kind: "text", delta: "the whole answer" },
  { kind: "turn_outcome", code: "turn_unsaved" },
];

const USER_ROW = { id: "u1", role: "user", content: "hello", events: null };

const DELIVERED_ROW = {
  id: "m1",
  role: "assistant",
  content: "the whole answer",
  events: DELIVERED_EVENTS,
};

const FAILED_ROW = {
  id: "m1",
  role: "assistant",
  content: "partial",
  events: [{ kind: "text", delta: "partial" }],
};

interface Routes {
  /** The saved conversation the reload GET returns. */
  saved: Record<string, unknown>[];
  /** Responses for POST .../messages, in order. */
  messages?: (() => Response)[];
  /** Responses for PATCH .../messages/{id}/edit, in order. */
  edit?: (() => Response)[];
}

/** Routes every fetch by URL; no turn is ever live (`active-turn` is a 404). */
function installFetch(routes: Routes): () => void {
  const original = globalThis.fetch;
  const messagesQueue = [...(routes.messages ?? [])];
  const editQueue = [...(routes.edit ?? [])];
  globalThis.fetch = vi.fn(
    async (url: string | URL | Request, init?: RequestInit) => {
      const u = url instanceof Request ? url.url : url.toString();
      if (u.endsWith("/active-turn")) {
        return json({ error: "turn_not_active" }, 404);
      }
      if (u.endsWith("/edit")) return (editQueue.shift() ?? (() => sse([])))();
      if (init?.method === "POST" && u.endsWith("/messages")) {
        return (messagesQueue.shift() ?? (() => sse([])))();
      }
      if (/\/v1\/conversations\/[^/]+$/.test(u)) {
        return json({
          id: "conv_1",
          persona_id: "p",
          title: "t",
          messages: routes.saved,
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

/** What the chat page hands the hook on a refresh: the saved rows, mapped. */
function refreshed(rows: Record<string, unknown>[]) {
  return rows.map((row) =>
    persistedToView(row as unknown as Parameters<typeof persistedToView>[0]),
  );
}

describe("useChat: the delivered notice after a refresh", () => {
  let restore: () => void = () => {};
  afterEach(() => restore());

  it("a saved delivered reply opens with the delivered failure", async () => {
    restore = installFetch({ saved: [USER_ROW, DELIVERED_ROW] });
    const { result } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, DELIVERED_ROW]), "p"),
    );

    await waitFor(() => expect(result.current.streaming).toBe(false));
    expect(result.current.error).toBe(true);
    expect(result.current.turnError?.code).toBe("turn_unsaved");
    expect(result.current.messages.at(-1)?.content).toBe("the whole answer");
  });

  it("a saved ordinary failure opens as it always did", async () => {
    restore = installFetch({ saved: [USER_ROW, FAILED_ROW] });
    const { result } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, FAILED_ROW]), "p"),
    );

    await waitFor(() => expect(result.current.streaming).toBe(false));
    expect(result.current.error).toBe(false);
    expect(result.current.turnError).toBeNull();
  });

  it("the next turn clears it", async () => {
    restore = installFetch({
      saved: [USER_ROW, DELIVERED_ROW],
      messages: [() => sse([chunkFrame("next answer"), DONE])],
    });
    const { result } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, DELIVERED_ROW]), "p"),
    );
    await waitFor(() =>
      expect(result.current.turnError?.code).toBe("turn_unsaved"),
    );

    await act(async () => {
      await result.current.send("something new");
    });
    expect(result.current.error).toBe(false);
    expect(result.current.turnError).toBeNull();
  });

  it("an edit that reruns the delivered turn does not show it while it streams", async () => {
    restore = installFetch({
      saved: [USER_ROW, DELIVERED_ROW],
      edit: [openSse],
    });
    const { result, unmount } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, DELIVERED_ROW]), "p"),
    );
    await waitFor(() =>
      expect(result.current.turnError?.code).toBe("turn_unsaved"),
    );

    act(() => {
      void result.current.editAndRerun("u1", "hello again");
    });
    await waitFor(() => expect(result.current.streaming).toBe(true));
    await waitFor(() =>
      expect(result.current.messages.at(-1)?.content).toBe("a new "),
    );
    expect(result.current.error).toBe(false);
    expect(result.current.turnError).toBeNull();
    unmount();
  });
});

describe("useChat: the delivered notice after a dropped stream", () => {
  let restore: () => void = () => {};
  afterEach(() => restore());

  it("the reattach finds no live turn and reads the delivered reply", async () => {
    restore = installFetch({
      saved: [USER_ROW, DELIVERED_ROW],
      messages: [() => droppedSse([chunkFrame("the whole answer")])],
    });
    const { result } = renderHook(() => useChat("conv_1", [], "p"));

    await act(async () => {
      await result.current.send("hello");
    });

    await waitFor(() =>
      expect(result.current.turnError?.code).toBe("turn_unsaved"),
    );
    expect(result.current.error).toBe(true);
    expect(result.current.streaming).toBe(false);
    // The reconcile replaced the optimistic turn with the saved one.
    expect(result.current.messages.map((m) => m.id)).toEqual(["u1", "m1"]);
    expect(result.current.messages.at(-1)?.content).toBe("the whole answer");
  });

  it("an ordinary failure behind the drop keeps the generic failure", async () => {
    restore = installFetch({
      saved: [USER_ROW, FAILED_ROW],
      messages: [() => droppedSse([chunkFrame("partial")])],
    });
    const { result } = renderHook(() => useChat("conv_1", [], "p"));

    await act(async () => {
      await result.current.send("hello");
    });

    await waitFor(() =>
      expect(result.current.messages.map((m) => m.id)).toEqual(["u1", "m1"]),
    );
    expect(result.current.error).toBe(true);
    expect(result.current.turnError).toBeNull();
  });
});
