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
        // Error after the frames are read: `error()` would discard a queued chunk.
        setTimeout(() => c.error(new TypeError("network connection lost")), 10);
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

const USER_ROW = {
  id: "u1",
  role: "user",
  content: "hello",
  events: null,
  streaming_status: null,
};

const DELIVERED_ROW = {
  id: "m1",
  role: "assistant",
  content: "the whole answer",
  events: DELIVERED_EVENTS,
  streaming_status: "error",
};

const FAILED_ROW = {
  id: "m1",
  role: "assistant",
  content: "partial",
  events: [{ kind: "text", delta: "partial" }],
  streaming_status: "error",
};

const COMPLETE_ROW = {
  id: "m1",
  role: "assistant",
  content: "the whole answer",
  events: [{ kind: "text", delta: "the whole answer" }],
  streaming_status: "complete",
};

interface Routes {
  /** The saved conversation the reload GET returns. */
  saved: Record<string, unknown>[];
  /** Responses for POST .../messages, in order. */
  messages?: (() => Response)[];
  /** Responses for PATCH .../messages/{id}/edit, in order. */
  edit?: (() => Response)[];
  /** Responses for POST .../messages/{id}/regenerate, in order. */
  regenerate?: (() => Response)[];
}

/** A request that never reached the turn (a gateway error without CORS, a reset). */
function unreachable(): Response {
  throw new TypeError("Failed to fetch");
}

/** How many times the saved conversation was fetched (each reload is one GET). */
let conversationGets = 0;

/** Routes every fetch by URL; no turn is ever live (`active-turn` is a 404). */
function installFetch(routes: Routes): () => void {
  const original = globalThis.fetch;
  const messagesQueue = [...(routes.messages ?? [])];
  const editQueue = [...(routes.edit ?? [])];
  const regenerateQueue = [...(routes.regenerate ?? [])];
  conversationGets = 0;
  globalThis.fetch = vi.fn(
    async (url: string | URL | Request, init?: RequestInit) => {
      const u = url instanceof Request ? url.url : url.toString();
      if (u.endsWith("/active-turn")) {
        return json({ error: "turn_not_active" }, 404);
      }
      if (u.endsWith("/edit")) return (editQueue.shift() ?? (() => sse([])))();
      if (u.endsWith("/regenerate")) {
        return (regenerateQueue.shift() ?? (() => sse([])))();
      }
      if (init?.method === "POST" && u.endsWith("/messages")) {
        return (messagesQueue.shift() ?? (() => sse([])))();
      }
      if (/\/v1\/conversations\/[^/]+$/.test(u)) {
        conversationGets += 1;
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

/**
 * PR #70 review: a request that never reached the server opened no turn. The
 * user's unsent message stays (the composer is already cleared), and the
 * previous reply's delivered notice is not pinned onto it. R9-429: the saved
 * conversation is read once, because the message may have arrived although its
 * answer was lost; that read used to drop the message, so there was none.
 */
describe("useChat: a request that never opened a turn", () => {
  let restore: () => void = () => {};
  afterEach(() => restore());

  it("send keeps the unsent message and looks once whether it arrived", async () => {
    restore = installFetch({
      saved: [USER_ROW, DELIVERED_ROW],
      messages: [unreachable],
    });
    const { result } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, DELIVERED_ROW]), "p"),
    );

    await act(async () => {
      await result.current.send("my carefully typed question");
    });

    expect(conversationGets).toBe(1);
    expect(
      result.current.messages.some(
        (m) => m.content === "my carefully typed question",
      ),
    ).toBe(true);
    expect(result.current.error).toBe(true);
    expect(result.current.turnError).toBeNull();
  });

  it("regenerate looks once whether it arrived, after its up-front reload", async () => {
    restore = installFetch({
      saved: [USER_ROW, FAILED_ROW],
      regenerate: [unreachable],
    });
    const { result } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, FAILED_ROW]), "p"),
    );

    await act(async () => {
      await result.current.regenerate("m1");
    });

    expect(conversationGets).toBe(2);
    expect(result.current.error).toBe(true);
    expect(result.current.streaming).toBe(false);
  });

  it("editAndRerun keeps the new wording, under the saved question", async () => {
    restore = installFetch({
      saved: [USER_ROW, FAILED_ROW],
      edit: [unreachable],
    });
    const { result } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, FAILED_ROW]), "p"),
    );

    await act(async () => {
      await result.current.editAndRerun("u1", "hello again");
    });

    expect(conversationGets).toBe(2);
    // The server still has the old question and its answer (R9-429).
    expect(result.current.messages.map((m) => m.content)).toEqual([
      "hello",
      "partial",
      "hello again",
      "",
    ]);
    expect(result.current.error).toBe(true);
  });
});

describe("useChat: a stream that drops after the turn opened is reconciled", () => {
  let restore: () => void = () => {};
  afterEach(() => restore());

  it("regenerate reconciles and reads the delivered reply", async () => {
    restore = installFetch({
      saved: [USER_ROW, DELIVERED_ROW],
      regenerate: [() => droppedSse([chunkFrame("the whole answer")])],
    });
    const { result } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, FAILED_ROW]), "p"),
    );

    await act(async () => {
      await result.current.regenerate("m1");
    });

    await waitFor(() =>
      expect(result.current.turnError?.code).toBe("turn_unsaved"),
    );
    // The up-front reload, then the reconcile after the drop.
    expect(conversationGets).toBe(2);
  });

  it("editAndRerun reconciles and reads the delivered reply", async () => {
    const saved: Record<string, unknown>[] = [USER_ROW, DELIVERED_ROW];
    restore = installFetch({
      saved,
      edit: [
        () => {
          // The server saves the new wording as a message of its own.
          saved[0] = { ...USER_ROW, id: "u2", content: "hello again" };
          return droppedSse([chunkFrame("the whole answer")]);
        },
      ],
    });
    const { result } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, FAILED_ROW]), "p"),
    );

    await act(async () => {
      await result.current.editAndRerun("u1", "hello again");
    });

    await waitFor(() =>
      expect(result.current.turnError?.code).toBe("turn_unsaved"),
    );
    expect(conversationGets).toBe(2);
  });

  it("a turn that completed behind the drop clears the failure", async () => {
    restore = installFetch({
      saved: [USER_ROW, COMPLETE_ROW],
      messages: [() => droppedSse([chunkFrame("the whole ")])],
    });
    const { result } = renderHook(() => useChat("conv_1", [], "p"));

    await act(async () => {
      await result.current.send("hello");
    });

    await waitFor(() =>
      expect(result.current.messages.map((m) => m.id)).toEqual(["u1", "m1"]),
    );
    expect(result.current.messages.at(-1)?.content).toBe("the whole answer");
    expect(result.current.error).toBe(false);
    expect(result.current.turnError).toBeNull();
  });
});

describe("useChat: a rerun replaces the delivered reply's outcome", () => {
  let restore: () => void = () => {};
  afterEach(() => restore());

  it("regenerate does not show the delivered notice while it streams", async () => {
    restore = installFetch({
      saved: [USER_ROW, DELIVERED_ROW],
      regenerate: [openSse],
    });
    const { result, unmount } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, DELIVERED_ROW]), "p"),
    );
    await waitFor(() =>
      expect(result.current.turnError?.code).toBe("turn_unsaved"),
    );

    act(() => {
      void result.current.regenerate("m1");
    });
    await waitFor(() => expect(result.current.streaming).toBe(true));
    await waitFor(() =>
      expect(result.current.messages.at(-1)?.content).toBe("a new "),
    );
    expect(result.current.error).toBe(false);
    expect(result.current.turnError).toBeNull();
    unmount();
  });

  it("editAndRerun never brings the cleared notice back for a render", async () => {
    const UNSAVED = `event: error\ndata: ${JSON.stringify({
      error: "turn_unsaved",
      message: "delivered",
      user_facing: true,
    })}\n\n`;
    restore = installFetch({
      saved: [USER_ROW, DELIVERED_ROW],
      messages: [() => sse([chunkFrame("the whole answer"), UNSAVED])],
      edit: [openSse],
    });
    const seen: (string | null)[] = [];
    const { result, unmount } = renderHook(() => {
      const chat = useChat("conv_1", [], "p");
      seen.push(chat.turnError?.code ?? null);
      return chat;
    });
    await act(async () => {
      await result.current.send("hello");
    });
    expect(result.current.turnError?.code).toBe("turn_unsaved");

    const start = seen.length;
    act(() => {
      void result.current.editAndRerun("u1", "hello again");
    });
    await waitFor(() =>
      expect(result.current.messages.at(-1)?.content).toBe("a new "),
    );
    const afterEdit = seen.slice(start);
    const firstCleared = afterEdit.indexOf(null);
    expect(firstCleared).toBeGreaterThanOrEqual(0);
    expect(afterEdit.slice(firstCleared)).not.toContain("turn_unsaved");
    unmount();
  });
});

describe("useChat: a plain mount", () => {
  let restore: () => void = () => {};
  afterEach(() => restore());

  // R9-437: it used to fetch nothing. After the Back button the page is an old
  // copy, so without a running turn the saved conversation is read once.
  it("finds no live turn and reads the saved conversation once", async () => {
    restore = installFetch({ saved: [USER_ROW, DELIVERED_ROW] });
    const { result } = renderHook(() =>
      useChat("conv_1", refreshed([USER_ROW, FAILED_ROW]), "p"),
    );

    await waitFor(() =>
      expect(vi.mocked(globalThis.fetch).mock.calls.length).toBeGreaterThan(0),
    );
    await new Promise((r) => setTimeout(r, 50));
    expect(conversationGets).toBe(1);
    expect(result.current.messages.at(-1)?.content).toBe("the whole answer");
  });
});

describe("useChat: reload for a rerun", () => {
  let restore: () => void = () => {};
  afterEach(() => restore());

  it("drops the tail reply's outcome in the same update", async () => {
    restore = installFetch({ saved: [USER_ROW, DELIVERED_ROW] });
    const { result } = renderHook(() => useChat("conv_1", [], "p"));
    // The page reads the conversation once on its own (R9-437). A rerun counts as
    // a turn, so there that read can never land after this one.
    await waitFor(() => expect(result.current.messages).toHaveLength(2));

    await act(async () => {
      await result.current.reload({ clearTailOutcome: true });
    });
    expect(result.current.messages.at(-1)?.content).toBe("the whole answer");
    expect(result.current.messages.at(-1)?.turnOutcome).toBeUndefined();
    expect(result.current.turnError).toBeNull();

    await act(async () => {
      await result.current.reload();
    });
    expect(result.current.messages.at(-1)?.turnOutcome).toBe("turn_unsaved");
  });
});
