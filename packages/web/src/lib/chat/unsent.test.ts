import { describe, expect, it } from "vitest";
import type { ChatMessageView } from "@/components/chat/message-element";
import { ApiError } from "@/lib/api/client";
import { persistedToView } from "./reduce-chat-event";
import {
  lastShownId,
  restoreWaiting,
  stillUnsent,
  type Unsent,
  waitingMessages,
  wasRefused,
} from "./unsent";

/**
 * R9-429: what a fresh copy of the saved conversation says about the messages
 * this page could not send. One that arrived after all is dropped, so it is not
 * sent twice. Any other stays.
 */

/** Saved rows, read as the page reads them. */
const question = (id: string, content: string, edited_from?: string) =>
  persistedToView({
    id,
    role: "user",
    content,
    channel: edited_from ? { edited_from } : null,
  });
const reply = (id: string, streaming_status = "complete") =>
  persistedToView({
    id,
    role: "assistant",
    content: "answer",
    streaming_status,
  });

function pair(id: string, content: string, unsent?: Unsent): ChatMessageView[] {
  return [
    { id: `own-${id}`, role: "user", content, unsent },
    { id: `own-${id}-reply`, role: "assistant", content: "", unsent },
  ];
}

const words = (rows: ChatMessageView[]) =>
  rows.filter((m) => m.role === "user").map((m) => m.content);

describe("stillUnsent", () => {
  it("keeps both rows of a message the server refused, whatever it has", () => {
    const refused = pair("a", "hello", {});
    expect(
      stillUnsent(refused, [question("s1", "hello"), reply("s2")]),
    ).toEqual(refused);
  });

  it("drops a message whose request broke off once it is among the saved ones", () => {
    const lost = pair("a", "hello", { maybeSaved: "hello" });
    expect(stillUnsent(lost, [reply("s0")])).toEqual(lost);
    expect(stillUnsent(lost, [question("s1", "hello"), reply("s2")])).toEqual(
      [],
    );
  });

  it("does not take a message that was on screen before for it", () => {
    const shown = [
      ...[question("s1", "hello"), reply("s2")],
      ...pair("a", "hello", { maybeSaved: "hello" }),
    ];
    expect(
      words(stillUnsent(shown, [question("s1", "hello"), reply("s2")])),
    ).toEqual(["hello"]);
  });

  it("does not take this page's own earlier message with the same words for it", () => {
    const shown = [
      ...pair("sent", "ok"),
      ...pair("a", "ok", { maybeSaved: "ok" }),
    ];
    const once = [question("s1", "ok"), reply("s2")];
    expect(words(stillUnsent(shown, once))).toEqual(["ok"]);
    expect(
      stillUnsent(shown, [...once, question("s3", "ok"), reply("s4")]),
    ).toEqual([]);
  });

  it("makes new words for a message that did arrive an edit of it", () => {
    const changed = pair("a", "Bergen", { maybeSaved: "Oslo" });
    const still = stillUnsent(changed, [question("s1", "Oslo"), reply("s2")]);
    expect(words(still)).toEqual(["Bergen"]);
    expect(still.map((m) => m.unsent)).toEqual([
      { edits: "s1" },
      { edits: "s1" },
    ]);
  });

  it("knows an edit that arrived by the message it replaced", () => {
    const lost = pair("a", "Oslo", { edits: "s1", maybeSaved: "Oslo" });
    const shown = [question("s1", "Oslo"), reply("s2"), ...lost];
    const plain = [question("s1", "Oslo"), reply("s2"), question("s3", "Oslo")];
    expect(words(stillUnsent(shown, plain))).toEqual(["Oslo"]);
    expect(stillUnsent(shown, [question("s4", "Oslo", "s1")])).toEqual([]);
  });

  it("puts the words of an edit under the message that is there again", () => {
    const old = [question("s1", "ok"), reply("s2")];
    const [first, answer] = old;
    const onItsWay = [{ ...first, content: "better", sending: {} }, answer];
    const arrived = [question("s3", "better", "s1"), reply("s4", "running")];
    for (const shown of [onItsWay, arrived]) {
      const [words, empty] = stillUnsent(shown, old);
      expect(words).toMatchObject({ role: "user", content: "better" });
      expect(words.unsent).toEqual({ edits: "s1", maybeSaved: "better" });
      expect(empty.unsent).toBe(words.unsent);
      expect(stillUnsent([...old, words, empty], arrived)).toEqual([]);
      expect(stillUnsent(shown, arrived)).toEqual([]);
    }
  });

  it("adds nothing for an edit that stands, or that was edited itself", () => {
    const edited = [question("s3", "better", "s1"), reply("s4")];
    const both = [question("s1", "ok"), reply("s2"), ...edited];
    expect(stillUnsent(both, both)).toEqual([]);
    const again = [question("s5", "best", "s3"), reply("s6")];
    expect(stillUnsent(edited, again)).toEqual([]);
    // The same, when this page has not read its own edit yet.
    const answered = [
      { ...question("s1", "better"), sending: {} },
      reply("s2"),
    ];
    expect(stillUnsent(answered, again)).toEqual([]);
  });

  it("keeps an edit that was undone when the old message was edited since", () => {
    const edited = [question("s3", "better", "s1"), reply("s4", "running")];
    const other = [question("s5", "best", "s1"), reply("s6")];
    const still = stillUnsent(edited, other);
    expect(words(still)).toEqual(["better"]);
    expect(still[0].unsent).toEqual({});
  });

  it("lets an edit follow the message it replaces to the server's id", () => {
    const shown = [
      ...pair("sent", "Oslo"),
      ...pair("a", "Bergen", { edits: "own-sent" }),
    ];
    const still = stillUnsent(shown, [question("s1", "Oslo"), reply("s2")]);
    expect(still.map((m) => m.unsent?.edits)).toEqual(["s1", "s1"]);
  });
});

describe("restoreWaiting: a page that loads anew (R9-432)", () => {
  const view = (rows: { id: string; role: string; content: string }[]) =>
    rows as ChatMessageView[];
  const old = view([question("s1", "ok"), reply("s2")]);
  /** What the next page gets from this one, through the browser's storage. */
  const keep = (shown: ChatMessageView[]) =>
    JSON.parse(JSON.stringify(waitingMessages(shown)));

  function onItsWay(id: string, content: string): ChatMessageView[] {
    const [sent, empty] = pair(id, content);
    return [{ ...sent, sending: {} }, empty];
  }

  it("brings back a message on its way as an unsent one", () => {
    const back = restoreWaiting(old, keep([...old, ...onItsWay("a", "hello")]));
    expect(words(back)).toEqual(["ok", "hello"]);
    expect(back.slice(-2).map((m) => m.unsent?.maybeSaved)).toEqual([
      "hello",
      "hello",
    ]);
  });

  it("drops it when the page came with it, or once a read shows it", () => {
    const kept = keep([...old, ...onItsWay("a", "ok")]);
    const now = [question("s1", "ok"), reply("s2"), question("s3", "ok")];
    expect(restoreWaiting(view(now), kept)).toEqual(now);
    // The Back button: the page is a copy from before the message.
    expect(stillUnsent(restoreWaiting(old, kept), now)).toEqual([]);
  });

  it("does not take an earlier message with the same words for it", () => {
    // "ok" was answered on this page, and a second "ok" is on its way.
    const kept = keep([...old, ...pair("a", "ok"), ...onItsWay("b", "ok")]);
    const one = [...old, ...view([question("s3", "ok"), reply("s4")])];
    expect(words(restoreWaiting(one, kept))).toEqual(["ok", "ok", "ok"]);
    const both = [...one, ...view([question("s5", "ok")])];
    expect(restoreWaiting(both, kept)).toEqual(both);
  });

  it("keeps it when another tab renewed the answer it followed", () => {
    const kept = keep([...old, ...onItsWay("a", "ok")]);
    const now = view([question("s1", "ok"), reply("s2-new")]);
    expect(words(restoreWaiting(now, kept))).toEqual(["ok", "ok"]);
  });

  it("brings back an edit on its way under the message it was for", () => {
    const [first, answer] = old;
    const kept = keep([{ ...first, content: "better", sending: {} }, answer]);
    const back = restoreWaiting(old, kept);
    expect(words(back)).toEqual(["ok", "better"]);
    expect(back.at(-1)?.unsent).toMatchObject({ edits: "s1" });
    // Once more, from the page that brought it back.
    expect(words(restoreWaiting(old, keep(back)))).toEqual(["ok", "better"]);

    const arrived = [question("s3", "better", "s1"), reply("s4")];
    expect(restoreWaiting(view(arrived), keep(back))).toEqual(arrived);
    expect(stillUnsent(back, arrived)).toEqual([]);
  });

  it("keeps an edit that arrived until its answer has ended", () => {
    const edited = question("s3", "better", "s1");
    const running = [edited, reply("s4", "running")];
    expect(words(restoreWaiting(old, keep(running)))).toEqual(["ok", "better"]);
    expect(restoreWaiting(running, keep(running))).toEqual(running);
    expect(keep([edited, reply("s4")])).toEqual([]);
  });

  it("knows the first message of a new conversation", () => {
    const kept = keep(onItsWay("a", "hello"));
    expect(words(restoreWaiting([], kept))).toEqual(["hello"]);
    const now = view([question("s1", "hello"), reply("s2")]);
    expect(restoreWaiting(now, kept)).toEqual(now);
  });

  it("keeps a refused message with its pictures, and nothing that was answered", () => {
    const images = [
      { workspace_path: "uploads/a.png", media_type: "image/png" },
    ];
    const [refused, empty] = pair("a", "look", {});
    const kept = keep([...pair("sent", "hi"), { ...refused, images }, empty]);
    expect(kept).toEqual([
      { id: "own-a", content: "look", images, unsent: {} },
    ]);
    expect(restoreWaiting(old, kept).at(-2)).toMatchObject({ images });
  });
});

describe("lastShownId: what a yes is about (R9-405)", () => {
  const answer = (id: string, more?: Partial<ChatMessageView>) =>
    ({ ...reply(id), ...more }) as ChatMessageView;

  it("is the persona's last message, whatever the person wrote since", () => {
    const shown = [answer("s1"), answer("s2"), ...pair("a", "hi").slice(0, 1)];
    expect(lastShownId(shown)).toBe("s2");
    expect(lastShownId([])).toBeUndefined();
  });

  it("is not the empty reply of a message that was not sent", () => {
    expect(lastShownId([answer("s1"), ...pair("a", "hi", {})])).toBe("s1");
  });

  it("is the saved id of a reply streamed here, and never the page's own", () => {
    const own = answer("own-a-reply");
    expect(lastShownId([answer("s1"), own])).toBeUndefined();
    expect(lastShownId([answer("s1"), { ...own, savedId: "s2" }])).toBe("s2");
  });

  it("is unknown for an answer that was renewed and not read again", () => {
    expect(lastShownId([answer("s1", { savedId: null })])).toBeUndefined();
  });

  it("stays with a message that is on its way, for the next page", () => {
    const [sent, empty] = pair("a", "yes");
    const sending = { lastShown: "s1" };
    const [kept] = waitingMessages([answer("s1"), { ...sent, sending }, empty]);
    expect(kept.unsent).toMatchObject({ maybeSaved: "yes", lastShown: "s1" });
  });
});

describe("wasRefused", () => {
  const answer = (status: number) =>
    new ApiError(status, undefined, {
      limit: null,
      remaining: null,
      reset: null,
      retryAfter: null,
    });

  it.each([402, 413, 422, 429])("%i: nothing was saved", (status) => {
    expect(wasRefused(answer(status))).toBe(true);
  });

  it.each([409, 500, 502, 504])("%i: it may have been saved", (status) => {
    expect(wasRefused(answer(status))).toBe(false);
  });

  it("no answer at all: it may have been saved", () => {
    expect(wasRefused(new TypeError("Failed to fetch"))).toBe(false);
  });
});
