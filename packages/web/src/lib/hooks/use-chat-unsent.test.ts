import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { readHelpLine } from "@/lib/api/refusal";
import { keptWaiting } from "@/lib/chat/drafts";
import { persistedToView } from "@/lib/chat/reduce-chat-event";
import { isOwnId } from "@/lib/chat/unsent";
import { type AttachedDoc, type ImageRef, useChat } from "./use-chat";

/**
 * R9-429: a message that could not be sent is never lost, and Retry or Edit on
 * it never touches an older answer. The fake server below keeps a conversation
 * the way the real one does, so each test can say what became of a request.
 */

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-jwt-token") }),
}));

interface Row {
  id: string;
  role: "user" | "assistant";
  content: string;
  channel?: { edited_from: string };
  streaming_status?: "running" | "complete" | "interrupted";
}

/**
 * What becomes of a request: answered, never there, there but its answer lost,
 * its answer broken off halfway for good, broken off by a network that stays away
 * while the server finishes the answer, failed or stopped before its first word (also
 * by a restart, with no server to ask for a while), begun without any text so far,
 * still without a sign of an answer, or refused with a status.
 */
type Fate =
  | "answered"
  | "unreachable"
  | "answer lost"
  | "broken off"
  | "broken off, still running"
  | "broken off, no network"
  | "answered, then no network"
  | "no word"
  | "stopped"
  | "ended by a restart"
  | "cut off by a restart"
  | "begun"
  | "on its way"
  | "busy, with a help line"
  | number;

/** The saved conversation, and how many turns were ever saved. */
let saved: Row[];
let turns: number;
/** What becomes of the next requests, in order; the rest is answered. */
let fates: Fate[];
/** Every request that asked for an answer, whether or not it arrived. */
let asked: string[];
let bodies: {
  content?: string;
  images?: ImageRef[];
  last_message_id?: string;
}[];
/** The answer of a turn that runs in another tab. */
let running: Row | null;
let offline: boolean;
let conversationReads: number;
/** Holds back what the next read of the conversation returns. */
let heldRead: Promise<void> | null;
/** Holds back the end of the answer that runs in another tab. */
let heldTail: Promise<void> | null;
/** The stream of the answer that runs in another tab breaks. */
let brokenTail: boolean;
/** That answer ends in this error. */
let failedTail: string | null;
/** Holds back the first look for a running answer. */
let heldLook: Promise<void> | null;

const originalFetch = globalThis.fetch;

function save(words: string, channel?: Row["channel"]): Row[] {
  turns += 1;
  const turn: Row[] = [
    { id: `u${turns}`, role: "user", content: words, channel },
    {
      id: `a${turns}`,
      role: "assistant",
      content: `answer to ${words}`,
      streaming_status: "complete",
    },
  ];
  saved = [...saved, ...turn];
  return turn;
}

function json(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function stream(text: string): Response {
  const frames = [
    `event: chunk\ndata: ${JSON.stringify({ delta: text, is_final: false })}\n\n`,
    `event: done\ndata: ${JSON.stringify({ tier: "mid", usage: {}, format_hints: {} })}\n\n`,
  ];
  return new Response(frames.join(""), {
    headers: { "Content-Type": "text/event-stream" },
  });
}

/** A stream that breaks after its first frame. */
function cutOff(frame: string): ReadableStream {
  let sent = false;
  return new ReadableStream({
    pull(c) {
      if (sent) return c.error(new TypeError("network error"));
      sent = true;
      c.enqueue(new TextEncoder().encode(frame));
    },
  });
}

/** Ask for an answer. `run` does what the server does when it takes the request. */
function ask(what: string, run: () => string): Response | Promise<Response> {
  asked.push(what);
  const fate = fates.shift() ?? "answered";
  if (typeof fate === "number") return json({ error: "refused" }, fate);
  if (fate === "busy, with a help line")
    return json(
      { error: "turn_already_active", context: { help_line: "A line." } },
      409,
    );
  if (fate === "unreachable") throw new TypeError("Failed to fetch");
  // The turn ended without a word, so the server gave the old rows back.
  if (fate.endsWith("by a restart")) offline = true;
  if (fate === "cut off by a restart")
    return new Response(cutOff("event: thinking\ndata: {}\n\n"), {
      headers: { "Content-Type": "text/event-stream" },
    });
  if (fate === "stopped" || fate === "ended by a restart")
    return new Response("", {
      headers: { "Content-Type": "text/event-stream" },
    });
  if (fate === "no word") {
    const error = { error: "turn_failed", message: "no model answered" };
    return new Response(`event: error\ndata: ${JSON.stringify(error)}\n\n`, {
      headers: { "Content-Type": "text/event-stream" },
    });
  }
  const answer = run();
  if (fate === "answered, then no network") {
    offline = true;
    return stream(answer);
  }
  if (fate === "answer lost") throw new TypeError("Failed to fetch");
  if (fate === "on its way") return new Promise<Response>(() => {});
  if (fate === "begun") {
    const frame = new TextEncoder().encode("event: thinking\ndata: {}\n\n");
    return new Response(
      new ReadableStream({ start: (c) => c.enqueue(frame) }),
      { headers: { "Content-Type": "text/event-stream" } },
    );
  }
  if (fate !== "answered") {
    if (fate === "broken off")
      saved = saved.map((m, i) =>
        i === saved.length - 1 ? { ...m, streaming_status: "interrupted" } : m,
      );
    else if (fate === "broken off, no network") offline = true;
    // The last text the server saved is older than what is on screen.
    else
      running = {
        id: saved[saved.length - 1].id,
        role: "assistant",
        content: "",
      };
    return new Response(
      cutOff(
        `event: chunk\ndata: ${JSON.stringify({ delta: "half", is_final: false })}\n\n`,
      ),
      { headers: { "Content-Type": "text/event-stream" } },
    );
  }
  return stream(answer);
}

beforeEach(() => {
  saved = [];
  turns = 0;
  save("first");
  fates = [];
  asked = [];
  bodies = [];
  running = null;
  offline = false;
  conversationReads = 0;
  heldRead = null;
  heldLook = null;
  heldTail = null;
  brokenTail = false;
  failedTail = null;
  globalThis.fetch = vi.fn(
    async (input: string | URL | Request, init?: RequestInit) => {
      if (offline) throw new TypeError("Failed to fetch");
      const url = input instanceof Request ? input.url : input.toString();
      if (url.endsWith("/active-turn/events")) {
        await heldTail;
        if (brokenTail)
          return new Response(cutOff("event: thinking\ndata: {}\n\n"), {
            headers: { "Content-Type": "text/event-stream" },
          });
        const answer = running;
        running = null;
        if (failedTail)
          return new Response(
            `event: error\ndata: ${JSON.stringify({ error: failedTail })}\n\n`,
            { headers: { "Content-Type": "text/event-stream" } },
          );
        saved = saved.map((m) =>
          m.id === answer?.id ? { ...m, streaming_status: "complete" } : m,
        );
        return stream("");
      }
      if (url.endsWith("/active-turn")) {
        await heldLook;
        return running
          ? json({ message_id: running.id, content: running.content })
          : json({ error: "turn_not_active" }, 404);
      }
      const [, id, action] = /\/messages\/([^/]+)\/(\w+)$/.exec(url) ?? [];
      if (action === "regenerate") {
        return ask(`regenerate ${id}`, () => {
          saved = saved.map((m) =>
            m.id === id ? { ...m, id: `${id}-new`, content: "new answer" } : m,
          );
          return "new answer";
        });
      }
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (action === "edit") {
        return ask(`edit ${id} ${body.content}`, () => {
          saved = saved.slice(
            0,
            saved.findIndex((m) => m.id === id),
          );
          return save(body.content, { edited_from: id })[1].content;
        });
      }
      if (url.endsWith("/messages")) {
        bodies.push(body);
        return ask(`send ${body.content}`, () => save(body.content)[1].content);
      }
      conversationReads += 1;
      // The server keeps the log of every answer, and the page shows that.
      const messages = saved.map((m) =>
        m.role === "user"
          ? m
          : { ...m, events: [{ kind: "text", delta: m.content }] },
      );
      const answer = json({ id: "conv_1", persona_id: "p", messages });
      await heldRead;
      return answer;
    },
  ) as unknown as typeof fetch;
});

afterEach(() => {
  globalThis.fetch = originalFetch;
});

/** Open the conversation as the page does, and wait until it is at rest. */
async function openChat(copy = saved) {
  const initial = copy.map((m) => persistedToView(m));
  const { result, unmount } = renderHook(() => useChat("conv_1", initial, "p"));
  await act(async () => {});
  const last = () => {
    const [question, reply] = result.current.messages.slice(-2);
    return { question, reply };
  };
  return {
    chat: result,
    leave: unmount,
    /** The words on screen, in order. */
    words: () => result.current.messages.map((m) => m.content),
    /** The last question and its answer. */
    last,
    send: (...message: Parameters<typeof result.current.send>) =>
      act(async () => result.current.send(...message)),
    retry: (id = last().reply.id) =>
      act(async () => result.current.regenerate(id)),
    edit: (words: string, id = last().question.id) =>
      act(async () => result.current.editAndRerun(id, words)),
    reload: () =>
      act(async () => {
        await result.current.reload();
      }),
  };
}

const FIRST = ["first", "answer to first"];

describe("useChat: a message that could not be sent", () => {
  it.each<Fate>(["unreachable", 402])(
    "(%s) goes again on Retry, and the last answer is left alone",
    async (fate) => {
      const { chat, words, send, retry } = await openChat();
      fates = [fate];
      await send("typed");
      expect(chat.current.error).toBe(true);
      expect(words()).toEqual([...FIRST, "typed", ""]);

      await retry();
      expect(asked).toEqual(["send typed", "send typed"]);
      expect(words()).toEqual([...FIRST, "typed", "answer to typed"]);
      expect(chat.current.error).toBe(false);
      expect(chat.current.messages.some((m) => m.unsent)).toBe(false);
    },
  );

  it.each<Fate>(["unreachable", 402])(
    "(%s) goes again with other words on Edit",
    async (fate) => {
      const { words, send, edit } = await openChat();
      fates = [fate];
      await send("typed");
      await edit(" typed better ");
      expect(asked).toEqual(["send typed", "send typed better"]);
      expect(words()).toEqual([
        ...FIRST,
        "typed better",
        "answer to typed better",
      ]);
    },
  );

  it("goes again with its pictures and documents", async () => {
    const { last, send, retry } = await openChat();
    const image: ImageRef = {
      workspace_path: "uploads/a.png",
      media_type: "image/png",
    };
    const document: AttachedDoc = {
      doc_ref: "d1",
      filename: "plan.pdf",
      format: "pdf",
      size_bytes: 10,
    };
    fates = [429];
    await send("look", [image], [document]);
    await retry(last().question.id);
    expect(bodies).toEqual([
      { content: "look", images: [image], last_message_id: "a1" },
      { content: "look", images: [image], last_message_id: "a1" },
    ]);
    expect(last().question).toMatchObject({
      images: [image],
      documents: [document],
    });
  });

  it("stays under the saved messages when the conversation is read again", async () => {
    const { words, send, reload } = await openChat();
    fates = [429, "unreachable"];
    await send("one");
    await send("two");
    save("from another tab");
    await reload();
    expect(words()).toEqual([
      ...FIRST,
      "from another tab",
      "answer to from another tab",
      "one",
      "",
      "two",
      "",
    ]);
  });

  it.each<Fate>(["unreachable", 402])(
    "(%s) goes once when Retry is pressed twice",
    async (fate) => {
      const { chat, last, send } = await openChat();
      fates = [fate];
      await send("typed");
      const { id } = last().reply;
      await act(async () => {
        await Promise.all([
          chat.current.regenerate(id),
          chat.current.regenerate(id),
        ]);
      });
      expect(asked).toEqual(["send typed", "send typed"]);
    },
  );

  it("is kept when it is the first of a new conversation", async () => {
    saved = [];
    const { words, send, reload, retry } = await openChat();
    fates = ["unreachable"];
    await send("hello");
    await reload();
    expect(words()).toEqual(["hello", ""]);
    await retry();
    expect(words()).toEqual(["hello", "answer to hello"]);
  });

  it("waits for another tab's answer, which is shown meanwhile", async () => {
    const { chat, words, send, retry } = await openChat();
    running = save("from another tab")[1];
    fates = [409];
    await send("typed");
    const others = [...FIRST, "from another tab", "answer to from another tab"];
    expect(words()).toEqual([...others, "typed", ""]);
    expect(chat.current.streaming).toBe(false);

    await retry();
    expect(words()).toEqual([...others, "typed", "answer to typed"]);
  });

  it("keeps its answer when it is sent while the page still looks for a running one", async () => {
    let release = () => {};
    heldLook = new Promise((resolve) => {
      release = resolve;
    });
    const { chat, words } = await openChat();
    running = { id: "a2", role: "assistant", content: "" };
    await act(async () => {
      const sending = chat.current.send("typed");
      release();
      await sending;
    });
    expect(words()).toEqual([...FIRST, "typed", "answer to typed"]);
    // Still the page's own rows: the look left them alone.
    for (const m of chat.current.messages.slice(-2)) {
      expect(isOwnId(m.id)).toBe(true);
    }
  });

  it("is not taken off the screen by an older read of the conversation", async () => {
    const { chat, words, send } = await openChat();
    let release = () => {};
    heldRead = new Promise((resolve) => {
      release = resolve;
    });
    let read: Promise<unknown> | undefined;
    await act(async () => {
      read = chat.current.reload();
    });
    await send("typed");
    await act(async () => {
      release();
      await read;
    });
    expect(words()).toEqual([...FIRST, "typed", "answer to typed"]);
  });
});

describe("useChat: a message that arrived although its answer was lost", () => {
  it("is shown as it was saved, and not sent again", async () => {
    const { chat, words, send } = await openChat();
    fates = ["answer lost"];
    await send("typed");
    expect(asked).toEqual(["send typed"]);
    expect(words()).toEqual([...FIRST, "typed", "answer to typed"]);
    expect(chat.current.messages.map((m) => m.id)).toEqual(
      saved.map((m) => m.id),
    );
    expect(chat.current.error).toBe(false);
  });

  it("is not sent again by Retry when it turned up later", async () => {
    const { chat, words, send, retry } = await openChat();
    fates = ["unreachable"];
    await send("typed");
    save("typed");
    await retry();
    expect(asked).toEqual(["send typed"]);
    expect(words()).toEqual([...FIRST, "typed", "answer to typed"]);
    expect(chat.current.error).toBe(false);
  });

  it("gets the new words of an Edit, instead of a second message", async () => {
    const { words, send, edit } = await openChat();
    fates = ["unreachable"];
    await send("typed");
    save("typed");
    await edit("typed better");
    expect(asked).toEqual(["send typed", "edit u2 typed better"]);
    expect(words()).toEqual([
      ...FIRST,
      "typed better",
      "answer to typed better",
    ]);
  });

  it("is not sent while the server cannot be asked whether it has it", async () => {
    const { chat, words, send, retry } = await openChat();
    offline = true;
    await send("typed");
    await retry();
    expect(asked).toEqual([]);
    expect(words()).toEqual([...FIRST, "typed", ""]);
    expect(chat.current.error).toBe(true);

    offline = false;
    await retry();
    expect(asked).toEqual(["send typed"]);
    expect(words()).toEqual([...FIRST, "typed", "answer to typed"]);
  });
});

describe("useChat: an answer that broke off here and is whole on the server", () => {
  /** Lose the network halfway through an answer, and get it back. */
  async function breakOff(how: "send" | "retry" | "edit") {
    const page = await openChat();
    fates = ["broken off, no network"];
    if (how === "send") await page.send("typed");
    else if (how === "retry") await page.retry();
    else await page.edit("typed");
    expect(page.words().at(-1)).toBe("half");
    expect(page.chat.current.error).toBe(true);
    offline = false;
    return page;
  }

  it.each(["send", "retry", "edit"] as const)(
    "(%s) is shown on Retry, and only the next Retry asks for another",
    async (how) => {
      const { chat, words, retry } = await breakOff(how);
      expect(asked).toHaveLength(1);
      const whole = saved.map((m) => m.content);

      await retry();
      expect(asked).toHaveLength(1);
      expect(words()).toEqual(whole);
      expect(chat.current.error).toBe(false);

      await retry();
      expect(asked).toHaveLength(2);
      expect(words().at(-1)).toBe("new answer");
    },
  );

  it("is shown by itself once there is a network again", async () => {
    const { chat, words } = await breakOff("send");
    act(() => {
      window.dispatchEvent(new Event("online"));
    });
    await waitFor(() =>
      expect(words()).toEqual([...FIRST, "typed", "answer to typed"]),
    );
    expect(chat.current.error).toBe(false);
    expect(asked).toEqual(["send typed"]);
  });

  it("finds a message that arrived without an answer then too", async () => {
    const { words, last, send } = await openChat();
    fates = ["unreachable"];
    await send("typed");
    expect(last().question.unsent).toBeTruthy();
    save("typed");
    act(() => {
      window.dispatchEvent(new Event("online"));
    });
    await waitFor(() =>
      expect(words()).toEqual([...FIRST, "typed", "answer to typed"]),
    );
  });
});

describe("useChat: a page that loads anew while a message is on its way (R9-432)", () => {
  /** Send "typed", and leave before there is any sign of an answer. */
  async function sendAndLeave() {
    const before = saved;
    const { chat, leave } = await openChat();
    fates = ["on its way"];
    await act(async () => {
      void chat.current.send("typed");
    });
    leave();
    return before;
  }

  it.each(["an old copy", "a new copy"])(
    "shows a message that arrived once, on %s of the page",
    async (copy) => {
      const before = await sendAndLeave();
      const page = await openChat(copy === "an old copy" ? before : saved);
      await waitFor(() =>
        expect(page.words()).toEqual([...FIRST, "typed", "answer to typed"]),
      );
      expect(page.chat.current.messages.some((m) => m.unsent)).toBe(false);
      expect(asked).toEqual(["send typed"]);
    },
  );

  it("asks the server before it sends one again that was not there yet", async () => {
    const before = await sendAndLeave();
    const later = saved;
    saved = before;
    const { words, last, retry } = await openChat();
    expect(words()).toEqual([...FIRST, "typed", ""]);
    expect(last().question.unsent).toBeTruthy();

    saved = later;
    await retry();
    expect(asked).toEqual(["send typed"]);
    expect(words()).toEqual([...FIRST, "typed", "answer to typed"]);
  });

  it.each(["was not answered", "was answered"])(
    "shows the wording of an Edit once when it %s",
    async (what) => {
      const before = saved;
      const { chat, leave } = await openChat();
      fates = ["on its way"];
      await act(async () => {
        void chat.current.editAndRerun("u1", "better");
      });
      leave();
      expect(asked).toEqual(["edit u1 better"]);
      if (what !== "was answered") saved = before;

      const { words, retry } = await openChat();
      if (what === "was answered") {
        await waitFor(() =>
          expect(words()).toEqual(["better", "answer to better"]),
        );
        return;
      }
      expect(words()).toEqual([...FIRST, "better", ""]);
      await retry();
      expect(asked).toEqual(["edit u1 better", "edit u1 better"]);
      expect(words()).toEqual(["better", "answer to better"]);
    },
  );

  it("keeps the wording of an accepted Edit until its turn has ended", async () => {
    const before = saved;
    const first = await openChat();
    fates = ["on its way"];
    await act(async () => {
      void first.chat.current.editAndRerun("u1", "better");
    });
    first.leave();
    // It arrived, and its answer runs without a word so far.
    saved = saved.map((m) =>
      m.role === "user"
        ? m
        : { ...m, content: "", streaming_status: "running" },
    );
    running = saved[1];
    let finish = () => {};
    heldTail = new Promise((resolve) => {
      finish = resolve;
    });

    const second = await openChat();
    expect(second.words()).toEqual(["better", ""]);
    expect(second.chat.current.messages.some((m) => m.unsent)).toBe(false);
    second.leave();

    const third = await openChat();
    expect(third.words()).toEqual(["better", ""]);
    saved = before;
    await act(async () => finish());
    expect(third.words()).toEqual([...FIRST, "better", ""]);
    third.leave();

    const fourth = await openChat();
    expect(fourth.words()).toEqual([...FIRST, "better", ""]);
    await fourth.retry();
    expect(asked).toEqual(["edit u1 better", "edit u1 better"]);
    expect(fourth.words()).toEqual(["better", "answer to better"]);
    expect(keptWaiting("conv_1")).toEqual([]);
  });

  it.each(["an Edit", "a Retry of an Edit"])(
    "keeps the new words of %s while the conversation is read first",
    async (what) => {
      const { chat, words, last, edit, leave } = await openChat();
      if (what !== "an Edit") {
        fates = [429];
        await edit("better");
        asked = [];
      }
      heldRead = new Promise(() => {});
      await act(async () => {
        if (what === "an Edit") void chat.current.editAndRerun("u1", "better");
        else void chat.current.regenerate(last().reply.id);
      });
      expect(asked).toEqual([]);
      expect(words()).toEqual([...FIRST, "better", ""]);
      leave();

      heldRead = null;
      const page = await openChat();
      expect(page.words()).toEqual([...FIRST, "better", ""]);
      await page.retry();
      expect(asked).toEqual(["edit u1 better"]);
      expect(page.words()).toEqual(["better", "answer to better"]);
    },
  );

  it("sends an Edit of a just sent question on the first Retry of a new page", async () => {
    const { chat, last, send, leave } = await openChat();
    await send("typed");
    const { id } = last().question;
    expect(isOwnId(id)).toBe(true);
    asked = [];
    heldRead = new Promise(() => {});
    await act(async () => {
      void chat.current.editAndRerun(id, "typed better");
    });
    leave();

    heldRead = null;
    const page = await openChat();
    await page.retry();
    expect(asked).toEqual(["edit u2 typed better"]);
    expect(page.words()).toEqual([
      ...FIRST,
      "typed better",
      "answer to typed better",
    ]);
  });

  it("counts any first frame of the answer as accepted", async () => {
    const { chat } = await openChat();
    fates = ["begun"];
    await act(async () => {
      void chat.current.send("typed");
    });
    await waitFor(() => expect(keptWaiting("conv_1")).toEqual([]));
    expect(chat.current.streaming).toBe(true);
  });
});

describe("useChat: the message of the persona a reply is about (R9-405)", () => {
  const named = () => bodies.map((b) => b.last_message_id);

  it("is the one on the page after a Retry and an Edit", async () => {
    const { send, retry, edit } = await openChat();
    await retry();
    await send("yes");
    await edit("better");
    await send("yes");
    expect(named()).toEqual(["a1-new", "a3"]);
  });

  it("is not guessed when the page only has its own id for it", async () => {
    const { send, reload } = await openChat();
    await send("one");
    await send("two");
    await reload();
    await send("three");
    expect(named()).toEqual(["a1", undefined, "a3"]);
  });

  it("is the newer one once the list was renewed in the background", async () => {
    const { send, reload } = await openChat();
    save("from another tab");
    await reload();
    await send("yes");
    expect(named()).toEqual(["a2"]);
  });

  it("stays the same for a message sent again, also from a new page", async () => {
    const { send, retry, reload, leave } = await openChat();
    fates = [429, 429];
    await send("yes");
    save("a newer question");
    await reload();
    await retry();
    leave();
    const page = await openChat();
    await page.retry();
    expect(named()).toEqual(["a1", "a1", "a1"]);
  });
});

describe("useChat: Retry and Edit on a turn that was saved", () => {
  it("renews the answer that has just come, once", async () => {
    const { chat, last, words, send } = await openChat();
    await send("typed");
    const { id } = last().reply;
    await act(async () => {
      await Promise.all([
        chat.current.regenerate(id),
        chat.current.regenerate(id),
      ]);
    });
    expect(asked).toEqual(["send typed", "regenerate a2"]);
    expect(words()).toEqual([...FIRST, "typed", "new answer"]);
  });

  it("edits the question that has just been answered", async () => {
    const { words, send, edit } = await openChat();
    await send("typed");
    await edit("typed better");
    expect(asked).toEqual(["send typed", "edit u2 typed better"]);
    expect(words()).toEqual([
      ...FIRST,
      "typed better",
      "answer to typed better",
    ]);
  });

  it("sends nothing when another tab went on, and shows that", async () => {
    const { words, retry, edit } = await openChat();
    save("from another tab");
    const now = [...FIRST, "from another tab", "answer to from another tab"];
    await retry("a1");
    expect(words()).toEqual(now);

    await edit("second thoughts", "u1");
    expect(words()).toEqual([...now, "second thoughts", ""]);
    expect(asked).toEqual([]);
  });

  it("does not renew an answer twice when the first new one was lost", async () => {
    const { chat, words, retry } = await openChat();
    fates = ["answer lost"];
    await retry();
    expect(words()).toEqual(["first", "new answer"]);
    expect(chat.current.error).toBe(false);
    expect(asked).toHaveLength(1);
  });

  it.each<Fate>(["unreachable", 429])(
    "(%s) a Retry that fails puts the old answer back",
    async (fate) => {
      const { chat, words, retry } = await openChat();
      fates = [fate];
      await retry();
      expect(words()).toEqual(FIRST);
      expect(chat.current.error).toBe(true);
    },
  );

  it.each<Fate>(["unreachable", 429])(
    "(%s) an Edit that fails keeps the old answer and the new words",
    async (fate) => {
      const { chat, words, edit, retry } = await openChat();
      fates = [fate];
      await edit("second thoughts");
      expect(words()).toEqual([...FIRST, "second thoughts", ""]);
      expect(chat.current.error).toBe(true);

      await retry();
      expect(asked).toEqual([
        "edit u1 second thoughts",
        "edit u1 second thoughts",
      ]);
      expect(words()).toEqual(["second thoughts", "answer to second thoughts"]);
    },
  );

  it("shows the old answer again when a Retry failed without a word", async () => {
    const { chat, words, retry } = await openChat();
    fates = ["no word"];
    await retry();
    expect(words()).toEqual(FIRST);
    expect(chat.current.error).toBe(true);
  });

  it.each<Fate>(["no word", "stopped"])(
    "keeps the new words of an Edit without a word in answer (%s)",
    async (fate) => {
      const { chat, words, edit, retry } = await openChat();
      fates = [fate];
      await edit("second thoughts");
      expect(words()).toEqual([...FIRST, "second thoughts", ""]);
      expect(chat.current.error).toBe(fate === "no word");

      await retry();
      expect(words()).toEqual(["second thoughts", "answer to second thoughts"]);
    },
  );

  describe.each<Fate>(["ended by a restart", "cut off by a restart"])(
    "an Edit %s before its first word",
    (fate) => {
      async function editAndLoseTheServer() {
        const page = await openChat();
        fates = [fate];
        await page.edit("second thoughts");
        expect(page.words()).toEqual(["second thoughts", ""]);
        offline = false;
        return page;
      }

      it("has its words under the old answer at the next read", async () => {
        const { words, reload, retry } = await editAndLoseTheServer();
        await reload();
        expect(words()).toEqual([...FIRST, "second thoughts", ""]);
        await retry();
        expect(words()).toEqual([
          "second thoughts",
          "answer to second thoughts",
        ]);
      });

      it.each(["Retry", "Edit"])("is sent again on %s", async (press) => {
        const { words, retry, edit } = await editAndLoseTheServer();
        const now = press === "Retry" ? "second thoughts" : "third thoughts";
        await (press === "Retry" ? retry() : edit(now));
        expect(asked).toEqual(["edit u1 second thoughts", `edit u1 ${now}`]);
        expect(words()).toEqual([now, `answer to ${now}`]);
      });

      it("has the words it was given since, once", async () => {
        const { words, edit, reload } = await editAndLoseTheServer();
        offline = true;
        await edit("third thoughts");
        offline = false;
        await reload();
        expect(words()).toEqual([...FIRST, "third thoughts", ""]);
      });

      it("keeps its words when Retry finds no server either", async () => {
        const { chat, words, retry } = await editAndLoseTheServer();
        offline = true;
        await retry();
        expect(words()).toEqual(["second thoughts", ""]);
        expect(chat.current.error).toBe(true);
        offline = false;
        await retry();
        expect(words()).toEqual([
          "second thoughts",
          "answer to second thoughts",
        ]);
      });
    },
  );

  it.each(["an Edit", "a Retry"])(
    "says that %s is being sent while the conversation is read, for a while",
    async (what) => {
      const { chat, last, send } = await openChat();
      if (what === "a Retry") {
        fates = ["unreachable"];
        await send("typed");
      }
      const limit = new AbortController();
      const timeout = vi
        .spyOn(AbortSignal, "timeout")
        .mockReturnValue(limit.signal);
      heldRead = new Promise(() => {});
      await act(async () => {
        if (what === "a Retry") void chat.current.regenerate(last().reply.id);
        else void chat.current.editAndRerun("u1", "typed");
      });
      expect(last().question).toMatchObject({
        content: "typed",
        looking: true,
      });
      expect(chat.current.streaming).toBe(true);

      const reads = vi.mocked(globalThis.fetch).mock.calls.map(([r]) => r);
      const read = reads.at(-1) as Request;
      expect(read.signal.aborted).toBe(false);
      await act(async () => limit.abort(new Error("too late")));
      expect(read.signal.aborted).toBe(true);
      timeout.mockRestore();
      expect(last().question.content).toBe("typed");
      expect(last().question.unsent).toBeTruthy();
      expect(last().question.looking).toBeUndefined();
      expect(chat.current.streaming).toBe(false);
      expect(chat.current.error).toBe(true);
    },
  );

  it.each<Fate>(["answered, then no network", "broken off, no network"])(
    "leaves the answer to an Edit on screen when Retry finds no server (%s)",
    async (fate) => {
      const { words, edit, retry } = await openChat();
      fates = [fate];
      await edit("better");
      const seen = words();
      expect(seen[1]).not.toBe("");
      await retry();
      expect(words()).toEqual(seen);
      await edit("best");
      expect(words()).toEqual([...seen, "best", ""]);
      expect(keptWaiting("conv_1").map((m) => m.content)).toEqual(["best"]);

      offline = false;
      await retry();
      expect(asked).toEqual(["edit u1 better", "edit u2 best"]);
      expect(words()).toEqual(["best", "answer to best"]);
    },
  );

  describe("an answered Edit that was not read back, with newer words under it", () => {
    async function openBoth() {
      const page = await openChat();
      fates = ["broken off, no network"];
      await page.edit("better");
      await page.edit("best");
      expect(page.words()).toEqual(["better", "half", "best", ""]);
      const [question, answer] = page.chat.current.messages;
      return { ...page, question, answer };
    }

    it("shows the whole answer on Retry, and sends nothing", async () => {
      const { chat, words, retry, answer } = await openBoth();
      await retry(answer.id);
      expect(words()).toEqual(["better", "half", "best", ""]);
      expect(chat.current.error).toBe(true);

      offline = false;
      await retry(answer.id);
      expect(asked).toEqual(["edit u1 better"]);
      expect(words()).toEqual(["better", "answer to better", "best", ""]);
      await retry();
      expect(asked).toEqual(["edit u1 better", "edit u2 best"]);
    });

    it("sends nothing on Retry when the server has undone that Edit", async () => {
      const { words, edit, retry, chat } = await openChat();
      fates = ["ended by a restart"];
      await edit("better");
      await edit("best");
      offline = false;
      await retry(chat.current.messages[1].id);
      expect(asked).toEqual(["edit u1 better"]);
      expect(words()).toEqual([...FIRST, "best", ""]);
    });

    it("keeps both wordings on another Edit", async () => {
      const { words, edit, question, leave } = await openBoth();
      await edit("third", question.id);
      const all = ["better", "half", "best", "", "third", ""];
      expect(words()).toEqual(all);
      const kept = keptWaiting("conv_1").map((m) => m.content);
      expect(kept).toEqual(["best", "third"]);
      leave();

      offline = false;
      const page = await openChat();
      expect(page.words()).toEqual([
        "better",
        "answer to better",
        ...all.slice(2),
      ]);
      await page.retry();
      expect(asked).toEqual(["edit u1 better", "edit u2 third"]);
      expect(page.words()).toEqual(["third", "answer to third", "best", ""]);
    });

    it("sends the newest words of another Edit once there is a server", async () => {
      const { words, edit, question } = await openBoth();
      offline = false;
      await edit("third", question.id);
      expect(asked).toEqual(["edit u1 better", "edit u2 third"]);
      expect(words()).toEqual(["third", "answer to third", "best", ""]);
    });
  });

  it("keeps the words of an undone Edit when another tab edited the message", async () => {
    const { words, edit, reload } = await openChat();
    fates = ["ended by a restart"];
    await edit("second thoughts");
    offline = false;
    saved = [];
    save("other words", { edited_from: "u1" });
    await reload();
    const now = ["other words", "answer to other words", "second thoughts", ""];
    expect(words()).toEqual(now);
    await reload();
    expect(words()).toEqual(now);
    expect(keptWaiting("conv_1")).toHaveLength(1);
  });

  it.each([
    ["Retry", "can not be read"],
    ["Retry", "can be read"],
    ["the network", "can not be read"],
  ])(
    "%s shows all of an answer it followed that broke off (the chat %s then)",
    async (by, then) => {
      running = save("typed")[1];
      const whole = saved;
      saved = saved.map((m) =>
        m.id === running?.id ? { ...m, streaming_status: "running" } : m,
      );
      let breakIt = () => {};
      heldTail = new Promise((resolve) => {
        breakIt = resolve;
      });
      brokenTail = true;
      const { chat, words, retry } = await openChat();
      expect(chat.current.streaming).toBe(true);
      offline = then === "can not be read";
      await act(async () => breakIt());
      expect(chat.current.streaming).toBe(false);
      expect(chat.current.error).toBe(offline);

      // Meanwhile the server finishes it.
      offline = false;
      running = null;
      saved = whole;
      if (by === "Retry") await retry();
      else await act(async () => window.dispatchEvent(new Event("online")));
      expect(asked).toEqual([]);
      await waitFor(() =>
        expect(words()).toEqual([...FIRST, "typed", "answer to typed"]),
      );
      expect(chat.current.error).toBe(false);
    },
  );

  it("keeps the new words of an Edit made offline", async () => {
    const { words, send, edit, reload, retry } = await openChat();
    await send("typed");
    offline = true;
    await edit("typed better");
    expect(words()).toEqual([
      ...FIRST,
      "typed",
      "answer to typed",
      "typed better",
      "",
    ]);

    offline = false;
    await reload();
    await retry();
    expect(words()).toEqual([
      ...FIRST,
      "typed better",
      "answer to typed better",
    ]);
  });
});

describe("useChat: why it failed (R9-430)", () => {
  it("hands over the refusal, and says nothing of a reload", async () => {
    const { chat, send } = await openChat();
    fates = [402];
    await send("typed");
    expect(chat.current.error).toBe(true);
    expect(chat.current.cause).toMatchObject({ status: 402 });
    expect(chat.current.reloaded).toBe(false);
  });

  it("says that another answer is running only while it runs", async () => {
    const { chat, words, last } = await openChat();
    running = save("from another tab")[1];
    let finish = () => {};
    heldTail = new Promise((resolve) => {
      finish = resolve;
    });
    fates = [409];
    let sending: Promise<void> | undefined;
    await act(async () => {
      sending = chat.current.send("typed");
    });
    expect(chat.current.streaming).toBe(true);
    expect(chat.current.cause).toMatchObject({ status: 409 });

    await act(async () => {
      finish();
      await sending;
    });
    expect(chat.current.error).toBe(false);
    expect(words().at(-2)).toBe("typed");
    expect(last().question.unsent).toBeTruthy();
  });

  it("keeps the help line when the other answer has ended (R9-493)", async () => {
    const { chat, send } = await openChat();
    fates = ["busy, with a help line"];
    await send("typed");
    expect(chat.current.streaming).toBe(false);
    expect(chat.current.error).toBe(true);
    expect(chat.current.over).toBe(true);
    expect(readHelpLine(chat.current.cause)).toBe("A line.");

    await send("again");
    expect(chat.current.error).toBe(false);
    expect(chat.current.over).toBe(false);
  });

  it("keeps the help line when the other answer fails (R9-493)", async () => {
    const { chat, send } = await openChat();
    running = save("from another tab")[1];
    failedTail = "turn_failed";
    fates = ["busy, with a help line"];
    await send("typed");
    expect(chat.current.turnError?.code).toBe("turn_failed");
    expect(readHelpLine(chat.current.cause)).toBe("A line.");
  });

  it("says that the conversation was reloaded when it was", async () => {
    const { chat, send } = await openChat();
    fates = ["broken off"];
    await send("typed");
    expect(chat.current.error).toBe(true);
    expect(chat.current.reloaded).toBe(true);
  });

  it("does not say so for a message that was not sent", async () => {
    const { chat, send } = await openChat();
    fates = ["unreachable"];
    await send("typed");
    expect(chat.current.error).toBe(true);
    expect(chat.current.reloaded).toBe(false);
  });
});

describe("useChat: opened from an old copy of the page (R9-437)", () => {
  /** Open the conversation as the Back button does: without its last exchange. */
  function openOldCopy() {
    const old = saved.map((m) => persistedToView(m));
    save("later");
    const { result } = renderHook(() => useChat("conv_1", old, "p"));
    return {
      chat: result,
      words: () => result.current.messages.map((m) => m.content),
    };
  }

  it("shows what was said since", async () => {
    const { chat, words } = openOldCopy();
    await waitFor(() =>
      expect(words()).toEqual([...FIRST, "later", "answer to later"]),
    );
    expect(chat.current.error).toBe(false);
  });

  it("leaves a message alone that was sent in the meantime", async () => {
    let release = () => {};
    heldRead = new Promise((resolve) => {
      release = resolve;
    });
    const { chat, words } = openOldCopy();
    await waitFor(() => expect(conversationReads).toBe(1));
    await act(async () => chat.current.send("typed"));
    await act(async () => release());
    expect(words()).toEqual([...FIRST, "typed", "answer to typed"]);
  });
});

describe("useChat: an answer whose stream broke off while it runs on (R9-442)", () => {
  it.each(["send", "retry", "edit"] as const)(
    "(%s) goes on in its own bubble, from where it stopped",
    async (how) => {
      const page = await openChat();
      let finish = () => {};
      heldTail = new Promise((resolve) => {
        finish = resolve;
      });
      fates = ["broken off, still running"];
      let going: Promise<void> | undefined;
      await act(async () => {
        const { send, regenerate, editAndRerun } = page.chat.current;
        if (how === "send") going = send("typed");
        else if (how === "retry") going = regenerate("a1");
        else going = editAndRerun("u1", "typed");
      });
      const rows = page.words().length;
      expect(rows).toBe(how === "send" ? 4 : 2);
      expect(page.words().at(-1)).toBe("half");
      expect(page.chat.current.streaming).toBe(true);

      await act(async () => {
        finish();
        await going;
      });
      expect(page.words()).toHaveLength(rows);
      expect(page.words().at(-1)).toBe(saved.at(-1)?.content);
      expect(page.chat.current.error).toBe(false);
    },
  );
});
