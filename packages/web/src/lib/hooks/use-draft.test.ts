import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";
import type { ChatMessageView } from "@/components/chat/message-element";
import { clearDrafts, forgetDraft } from "@/lib/chat/drafts";
import { useDraft } from "./use-draft";

/** R9-432: what a person typed is there again when the page loads anew. */

function open(messages: ChatMessageView[] = [], conversation = "c1") {
  const { result, rerender, unmount } = renderHook(
    (p: { id: string; messages: ChatMessageView[] }) =>
      useDraft(p.id, p.messages),
    { initialProps: { id: conversation, messages } },
  );
  return {
    text: () => result.current[0],
    type: (text: string) => act(() => result.current[1](text)),
    show: (next: ChatMessageView[], id = conversation) =>
      rerender({ id, messages: next }),
    leave: unmount,
  };
}

const sent = (reply: Partial<ChatMessageView>): ChatMessageView[] => [
  { id: "own-q", role: "user", content: "hello" },
  { id: "own-a", role: "assistant", content: "", ...reply },
];

beforeEach(() => window.sessionStorage.clear());

describe("useDraft", () => {
  it("gives back what was typed, in its own conversation only", () => {
    const page = open();
    page.type("half a mess");
    page.leave();
    expect(open([], "c2").text()).toBe("");
    expect(open().text()).toBe("half a mess");
  });

  it("does not carry the text over when the conversation changes", () => {
    const page = open();
    page.type("for the first");
    page.show([], "c2");
    expect(page.text()).toBe("");
    page.show([], "c1");
    expect(page.text()).toBe("for the first");
  });

  it("keeps a sent message until its answer begins", () => {
    const page = open();
    page.type("hello");
    page.type("");
    page.show(sent({ streaming: true }));
    page.leave();
    expect(open().text()).toBe("hello");

    const again = open();
    again.type("");
    again.show(sent({ streaming: true, content: "Hi" }));
    again.leave();
    expect(open().text()).toBe("");
  });

  it("does not clear what was typed while the answer was on its way", () => {
    const page = open();
    page.show(sent({ streaming: true }));
    page.type("one more thing");
    page.show(sent({ streaming: true, content: "Hi" }));
    page.leave();
    expect(open().text()).toBe("one more thing");
  });

  it("gives back an unsent message with what was typed after it", () => {
    const page = open();
    page.show(sent({}).map((m) => ({ ...m, unsent: {} })));
    page.type("and this");
    page.leave();
    expect(open().text()).toBe("hello\n\nand this");
  });

  it("does not give back a message that was saved after all", () => {
    const page = open();
    page.show(sent({ streaming: true }));
    page.leave();
    expect(open([{ id: "m1", role: "user", content: "hello" }]).text()).toBe(
      "",
    );
  });

  it("forgets a deleted conversation, and everything at sign-out", () => {
    for (const forget of [() => forgetDraft("c1"), clearDrafts]) {
      const page = open();
      page.type("secret");
      page.leave();
      window.sessionStorage.setItem("other", "stays");
      forget();
      expect(open().text()).toBe("");
      expect(window.sessionStorage.getItem("other")).toBe("stays");
    }
  });
});
