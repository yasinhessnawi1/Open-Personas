import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useChat } from "./use-chat";

/** TC0: `useChat.stop` ends the streaming answer through the existing route. */

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-jwt-token") }),
}));

const CANCEL =
  "http://localhost:8000/v1/conversations/conv_1/active-turn/cancel";

function json(obj: unknown, status = 200): Response {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** The server: a turn stream the test ends by hand, and a scripted cancel route. */
let cancels: { url: string; method: string }[];
let answerCancel: () => Promise<Response>;
let savedStatus: string;
let reloads: number;
let streams: ReadableStreamDefaultController<Uint8Array>[];
let live: boolean;
let turnId: string | null;
let reloadFails: boolean;
/** The question the server has saved. An edit replaces it with a new message. */
let question: { id: string; role: string; content: string };
const original = globalThis.fetch;

function endStream(): void {
  streams.at(-1)?.close();
}

beforeEach(() => {
  cancels = [];
  answerCancel = async () => json({ status: "cancelling" }, 202);
  savedStatus = "cancelled";
  reloads = 0;
  streams = [];
  live = false;
  turnId = null;
  reloadFails = false;
  question = { id: "u1", role: "user", content: "hi" };
  globalThis.fetch = vi.fn(
    async (url: string | URL | Request, init?: RequestInit) => {
      const u = url instanceof Request ? url.url : url.toString();
      if (u.startsWith(CANCEL)) {
        cancels.push({
          url: u,
          method: url instanceof Request ? url.method : (init?.method ?? "GET"),
        });
        return answerCancel();
      }
      if (u.endsWith("/active-turn")) {
        return live
          ? json({
              message_id: "m1",
              streaming_status: "running",
              content: "",
            })
          : json({ error: "turn_not_active" }, 404);
      }
      if (/\/v1\/conversations\/[^/]+$/.test(u)) {
        reloads += 1;
        if (reloadFails) throw new TypeError("offline");
        return json({
          id: "conv_1",
          persona_id: "p",
          messages: [
            question,
            {
              id: "m1",
              role: "assistant",
              content: "partial",
              streaming_status: savedStatus,
              events: [{ kind: "text", delta: "partial" }],
            },
          ],
        });
      }
      if (u.endsWith("/edit"))
        question = { id: "u2", role: "user", content: "hi there" };
      return new Response(
        new ReadableStream<Uint8Array>({
          start(c) {
            streams.push(c);
            c.enqueue(
              new TextEncoder().encode(
                `event: chunk\ndata: ${JSON.stringify({ delta: "partial", is_final: false })}\n\n`,
              ),
            );
            init?.signal?.addEventListener("abort", () =>
              c.error(new DOMException("aborted", "AbortError")),
            );
          },
        }),
        {
          status: 200,
          headers: {
            "Content-Type": "text/event-stream",
            ...(turnId ? { "X-Turn-Message-Id": turnId } : {}),
          },
        },
      );
    },
  ) as unknown as typeof fetch;
});

afterEach(() => {
  globalThis.fetch = original;
});

const SAVED = [
  { id: "u1", role: "user", content: "hi" },
  { id: "m1", role: "assistant", content: "old" },
];

type Start = "send" | "regenerate" | "edit" | "reattach";

async function streamingTurn(start: Start = "send") {
  live = start === "reattach";
  const view = renderHook(() =>
    useChat("conv_1", start === "send" ? [] : SAVED, "p"),
  );
  await act(async () => {
    const chat = view.result.current;
    if (start === "send") void chat.send("hi");
    if (start === "regenerate") void chat.regenerate("m1");
    if (start === "edit") void chat.editAndRerun("u1", "hi there");
  });
  await waitFor(() =>
    expect(view.result.current.messages.at(-1)?.content).toContain("partial"),
  );
  expect(view.result.current.streaming).toBe(true);
  reloads = 0;
  return view;
}

describe("useChat.stop", () => {
  it.each<Start>(["send", "regenerate", "edit", "reattach"])(
    "stops a turn begun by %s, then shows its saved state",
    async (start) => {
      const { result } = await streamingTurn(start);
      let stopped: Promise<boolean> | undefined;
      await act(async () => {
        stopped = result.current.stop();
      });
      // A reattached turn's id is known without the header.
      const id = start === "reattach" ? "?message_id=m1" : "";
      expect(cancels).toEqual([{ url: `${CANCEL}${id}`, method: "POST" }]);
      // The answer is still ending: nothing is reloaded under a live stream.
      expect(result.current.stopping).toBe(true);
      expect(result.current.streaming).toBe(true);
      expect(reloads).toBe(0);

      await act(async () => endStream());
      await act(async () => {
        expect(await stopped).toBe(true);
      });
      expect(reloads).toBeGreaterThan(0);
      expect(result.current.streaming).toBe(false);
      expect(result.current.stopping).toBe(false);
      expect(result.current.error).toBe(false);
      expect(result.current.messages.at(-1)).toMatchObject({
        id: "m1",
        content: "partial",
        streamingStatus: "cancelled",
      });
    },
  );

  it.each<Start>(["send", "regenerate", "edit"])(
    "names the answer it stops (%s), so a late stop cannot end the next one",
    async (start) => {
      turnId = "msg_7";
      const { result } = await streamingTurn(start);
      let stopped: Promise<boolean> | undefined;
      await act(async () => {
        stopped = result.current.stop();
      });
      await waitFor(() => expect(cancels).toHaveLength(1));
      await act(async () => endStream());
      await act(async () => {
        await stopped;
      });
      expect(cancels[0].url).toBe(`${CANCEL}?message_id=msg_7`);
    },
  );

  it("shows the saved answer when the stopped stream never ends", async () => {
    const { result } = await streamingTurn();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      let stopped: Promise<boolean> | undefined;
      await act(async () => {
        stopped = result.current.stop();
      });
      // The accepted stop has started its own wait.
      while (vi.getTimerCount() === 0) {
        await new Promise((resolve) => setImmediate(resolve));
      }
      await act(async () => {
        await vi.advanceTimersByTimeAsync(4900);
      });
      expect(result.current.stopping).toBe(true);
      expect(reloads).toBe(0);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(200);
        expect(await stopped).toBe(true);
      });
      expect(reloads).toBeGreaterThan(0);
      expect(result.current.streaming).toBe(false);
      expect(result.current.stopping).toBe(false);
      expect(result.current.messages.at(-1)).toMatchObject({
        id: "m1",
        streamingStatus: "cancelled",
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not look alive when that saved answer cannot be loaded", async () => {
    const { result } = await streamingTurn();
    reloadFails = true;
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      let stopped: Promise<boolean> | undefined;
      await act(async () => {
        stopped = result.current.stop();
      });
      while (vi.getTimerCount() === 0) {
        await new Promise((resolve) => setImmediate(resolve));
      }
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5100);
        expect(await stopped).toBe(true);
      });
      expect(reloads).toBeGreaterThan(0);
      expect(result.current.streaming).toBe(false);
      expect(result.current.messages.at(-1)).toMatchObject({
        content: "partial",
        streaming: false,
        working: false,
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("on a 404 because the answer just ended, shows how it was saved", async () => {
    savedStatus = "complete";
    const { result } = await streamingTurn();
    answerCancel = async () => {
      endStream();
      return json({ error: "turn_not_active" }, 404);
    };
    await act(async () => {
      expect(await result.current.stop()).toBe(true);
    });
    expect(cancels).toHaveLength(1);
    expect(reloads).toBe(1);
    expect(result.current.messages.at(-1)?.streamingStatus).toBe("complete");
  });

  it("asks again when the turn had not started yet", async () => {
    const { result } = await streamingTurn();
    const answers = [404, 202];
    answerCancel = async () => json({}, answers.shift());
    let stopped: Promise<boolean> | undefined;
    await act(async () => {
      stopped = result.current.stop();
    });
    await waitFor(() => expect(cancels).toHaveLength(2));
    await act(async () => endStream());
    await act(async () => {
      expect(await stopped).toBe(true);
    });
    expect(result.current.messages.at(-1)?.streamingStatus).toBe("cancelled");
  });

  it.each([
    ["a server error", async () => json({ error: "boom" }, 500)],
    ["no connection", async () => Promise.reject(new TypeError("offline"))],
  ])(
    "%s leaves the answer running and allows another press",
    async (_name, answer) => {
      const { result } = await streamingTurn();
      answerCancel = answer;
      await act(async () => {
        expect(await result.current.stop()).toBe(false);
      });
      expect(result.current.streaming).toBe(true);
      expect(result.current.stopping).toBe(false);
      expect(reloads).toBe(0);

      await act(async () => {
        await result.current.stop();
      });
      expect(cancels).toHaveLength(2);
    },
  );

  it("two presses send one request", async () => {
    const { result } = await streamingTurn();
    let presses: Promise<boolean[]> | undefined;
    await act(async () => {
      presses = Promise.all([result.current.stop(), result.current.stop()]);
    });
    await act(async () => endStream());
    await act(async () => {
      await presses;
    });
    expect(cancels).toHaveLength(1);
  });

  it("does nothing when no answer is streaming", async () => {
    const { result } = renderHook(() => useChat("conv_1", [], "p"));
    await waitFor(() => expect(reloads).toBe(1)); // the read when a chat opens
    reloads = 0;
    await act(async () => {
      expect(await result.current.stop()).toBe(true);
    });
    expect(cancels).toHaveLength(0);
    expect(reloads).toBe(0);
  });

  it("leaving the page does not stop the answer", async () => {
    const { unmount } = await streamingTurn();
    unmount();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(cancels).toHaveLength(0);
  });
});
