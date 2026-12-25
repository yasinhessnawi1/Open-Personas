import { describe, expect, it } from "vitest";
import type { ChatMessageView } from "@/components/chat/message-element";
import { ApiError } from "@/lib/api/client";
import { stillUnsent, type Unsent, wasRefused } from "./unsent";

/**
 * R9-429: what a fresh copy of the saved conversation says about the messages
 * this page could not send. One that arrived after all is dropped, so it is not
 * sent twice. Any other stays.
 */

const question = (id: string, content: string, edited_from?: string) => ({
  id,
  role: "user",
  content,
  channel: edited_from ? { edited_from } : null,
});
const reply = (id: string) => ({ id, role: "assistant", content: "answer" });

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

  it("lets an edit follow the message it replaces to the server's id", () => {
    const shown = [
      ...pair("sent", "Oslo"),
      ...pair("a", "Bergen", { edits: "own-sent" }),
    ];
    const still = stillUnsent(shown, [question("s1", "Oslo"), reply("s2")]);
    expect(still.map((m) => m.unsent?.edits)).toEqual(["s1", "s1"]);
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
