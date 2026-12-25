import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  clearDrafts,
  forgetDraft,
  keepWaiting,
  keptWaiting,
} from "@/lib/chat/drafts";
import { useDraft } from "./use-draft";

/** R9-432: what a person typed is there again when the page loads anew. */

function open(conversation = "c1") {
  const { result, rerender, unmount } = renderHook(
    (id: string) => useDraft(id),
    { initialProps: conversation },
  );
  return {
    text: () => result.current[0],
    type: (text: string) => act(() => result.current[1](text)),
    show: (id: string) => rerender(id),
    leave: unmount,
  };
}

describe("useDraft", () => {
  it("gives back what was typed, in its own conversation only", () => {
    const page = open();
    page.type("half a mess");
    page.leave();
    expect(open("c2").text()).toBe("");
    expect(open().text()).toBe("half a mess");
  });

  it("does not carry the text over when the conversation changes", () => {
    const page = open();
    page.type("for the first");
    page.show("c2");
    expect(page.text()).toBe("");
    page.show("c1");
    expect(page.text()).toBe("for the first");
  });

  it("does not give back what left the box", () => {
    const page = open();
    page.type("hello");
    page.type("");
    page.leave();
    expect(open().text()).toBe("");
  });

  it("keeps nothing of a chat that is still open after the sign-out", () => {
    const page = open();
    page.type("a diary");
    clearDrafts();
    page.type("a diary, and more");
    page.leave();
    expect(open().text()).toBe("");

    // Signed in again: a chat that is opened keeps what is typed.
    const next = open();
    next.type("hello");
    next.leave();
    expect(open().text()).toBe("hello");
  });

  it("gives back nothing rather than an older text when the storage is full", () => {
    const page = open();
    page.type("hello");
    const full = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new DOMException("full", "QuotaExceededError");
      });
    page.type("hello, and a very long text");
    full.mockRestore();
    page.leave();
    expect(open().text()).toBe("");
  });

  it("forgets a deleted conversation, and everything at sign-out", () => {
    for (const forget of [() => forgetDraft("c1"), clearDrafts]) {
      const page = open();
      page.type("secret");
      page.leave();
      keepWaiting("c1", [{ id: "own-1", content: "secret", unsent: {} }]);
      window.sessionStorage.setItem("other", "stays");
      forget();
      expect(open().text()).toBe("");
      expect(keptWaiting("c1")).toEqual([]);
      expect(window.sessionStorage.getItem("other")).toBe("stays");
    }
  });
});
