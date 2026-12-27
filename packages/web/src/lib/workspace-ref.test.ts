import { describe, expect, it } from "vitest";
import { isContentAddressedRef, workspaceFetchCache } from "./workspace-ref";

const HASH = "0123456789abcdef0123456789abcdef";

describe("the refs whose bytes can never change", () => {
  it.each([`uploads/${HASH}.png`, `files/${HASH}/lease.pdf`])(
    "%s is one, and may come from the browser cache",
    (ref) => {
      expect(isContentAddressedRef(ref)).toBe(true);
      expect(workspaceFetchCache(ref)).toBe("default");
    },
  );

  it.each([
    "conversations/c1/documents/lease-0123abcd.pdf",
    "uploads/lease.pdf",
    "out/chart.png",
    "files/notes/lease.pdf",
    `files/notes/${HASH}.pdf`,
    `uploads/${HASH}0.png`,
    "",
  ])("%s is not one, and is always asked for again", (ref) => {
    expect(isContentAddressedRef(ref)).toBe(false);
    expect(workspaceFetchCache(ref)).toBe("no-store");
  });
});
