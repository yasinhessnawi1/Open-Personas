/**
 * `useAccount` (cloud), the sign-out action drops what the browser holds for the
 * account (cached persona portraits, the bell's notices) before it drops the session.
 */
import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { accountKey } from "@/lib/account-storage";
import {
  authedImageCacheKey,
  clearAuthedImageCache,
  loadCachedImage,
  peekCachedImage,
} from "@/lib/authed-image-cache";
import { allowDrafts, keepDraft, keptDraft } from "@/lib/chat/drafts";

const clerkSignOut = vi.fn();
vi.mock("@clerk/nextjs", () => ({
  useUser: () => ({ user: { fullName: "Ada", username: "ada" } }),
  useClerk: () => ({ signOut: clerkSignOut, openUserProfile: vi.fn() }),
}));

import { useAccount } from "./account.cloud";

describe("useAccount (cloud) sign out", () => {
  beforeEach(() => {
    clerkSignOut.mockReset();
    globalThis.URL.createObjectURL = vi.fn(() => "blob:portrait");
    globalThis.URL.revokeObjectURL = vi.fn();
    clearAuthedImageCache();
  });

  it("revokes the cached portraits and signs out", async () => {
    const key = authedImageCacheKey("p1", "uploads/abc.png");
    await loadCachedImage(key, async () => ({ size: 10 }) as Blob);
    expect(peekCachedImage(key)).toBe("blob:portrait");

    const { result } = renderHook(() => useAccount());
    result.current.signOut?.();

    expect(peekCachedImage(key)).toBeNull();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:portrait");
    expect(clerkSignOut).toHaveBeenCalled();
  });

  it("forgets what was typed in a chat and not sent (R9-432)", () => {
    allowDrafts();
    keepDraft("c1", "a diary");
    expect(keptDraft("c1")).toBe("a diary");
    // Before the session ends: signing out may leave the page at once.
    clerkSignOut.mockImplementation(() => expect(keptDraft("c1")).toBeNull());
    const { result } = renderHook(() => useAccount());
    result.current.signOut?.();
    expect(clerkSignOut).toHaveBeenCalledOnce();
  });

  it("R9-435: leaves nothing of the account in the browser's storage", async () => {
    window.localStorage.setItem(accountKey("user_a", "notifications"), "[]");
    window.sessionStorage.setItem(accountKey("user_a", "draft"), "a diary");
    window.localStorage.setItem("theme", "dark");
    // Gone before the session is: signing out may leave the page at once.
    clerkSignOut.mockImplementation(() => {
      expect(Object.keys(window.localStorage)).toEqual(["theme"]);
      expect(window.sessionStorage).toHaveLength(0);
    });

    const { result } = renderHook(() => useAccount());
    await result.current.signOut?.();

    expect(clerkSignOut).toHaveBeenCalledOnce();
    window.localStorage.clear();
  });
});
