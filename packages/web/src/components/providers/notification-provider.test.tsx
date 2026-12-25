/**
 * Spec 35 cluster L (D-35-10 / D-35-11) — NotificationProvider / useNotify.
 *
 * Verifies the façade contract: every notify() surfaces a sonner toast (mocked);
 * consequential levels (error/success) persist into the bell feed + bump the
 * unread count; transient info/warning don't persist unless opted in; markAllRead
 * clears unread; clear empties; the feed round-trips through localStorage + is
 * capped at FEED_CAP.
 */

import { act, render, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const toastFns = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
  loading: vi.fn(() => "auto-id-1"),
}));
vi.mock("@/components/patterns/toast", () => ({ toast: toastFns }));

import {
  FEED_CAP,
  NotificationProvider,
  useNotify,
} from "./notification-provider";

const bellOf =
  (accountId: string | null) =>
  ({ children }: { children: ReactNode }) => (
    <NotificationProvider accountId={accountId}>
      {children}
    </NotificationProvider>
  );
const wrapper = bellOf("user_a");

beforeEach(() => {
  window.localStorage.clear();
  vi.clearAllMocks();
});

describe("NotificationProvider / useNotify", () => {
  it("surfaces a toast for every level + persists consequential ones", () => {
    const { result } = renderHook(() => useNotify(), { wrapper });

    act(() => result.current.notify({ level: "success", title: "Saved" }));
    expect(toastFns.success).toHaveBeenCalledWith("Saved", undefined);
    expect(result.current.entries).toHaveLength(1);
    expect(result.current.unreadCount).toBe(1);

    act(() =>
      result.current.notify({ level: "error", title: "Failed", body: "x" }),
    );
    expect(toastFns.error).toHaveBeenCalledWith("Failed", { description: "x" });
    expect(result.current.entries).toHaveLength(2);
    expect(result.current.unreadCount).toBe(2);
    // Newest first.
    expect(result.current.entries[0].title).toBe("Failed");
  });

  it("does NOT persist transient info/warning unless opted in", () => {
    const { result } = renderHook(() => useNotify(), { wrapper });

    act(() => result.current.notify({ level: "info", title: "FYI" }));
    expect(toastFns.info).toHaveBeenCalled();
    expect(result.current.entries).toHaveLength(0);

    // Opt-in: a low-balance warning persists by passing persist: true.
    act(() =>
      result.current.notify({
        level: "warning",
        title: "Low balance",
        persist: true,
      }),
    );
    expect(result.current.entries).toHaveLength(1);
  });

  it("markAllRead zeroes the unread count; clear empties the feed", () => {
    const { result } = renderHook(() => useNotify(), { wrapper });
    act(() => result.current.notify({ level: "success", title: "A" }));
    act(() => result.current.notify({ level: "success", title: "B" }));
    expect(result.current.unreadCount).toBe(2);

    act(() => result.current.markAllRead());
    expect(result.current.unreadCount).toBe(0);
    expect(result.current.entries).toHaveLength(2);

    act(() => result.current.clear());
    expect(result.current.entries).toHaveLength(0);
  });

  it("caps the feed at FEED_CAP (newest kept)", () => {
    const { result } = renderHook(() => useNotify(), { wrapper });
    act(() => {
      for (let i = 0; i < FEED_CAP + 5; i++) {
        result.current.notify({ level: "success", title: `n${i}` });
      }
    });
    expect(result.current.entries).toHaveLength(FEED_CAP);
    expect(result.current.entries[0].title).toBe(`n${FEED_CAP + 4}`);
  });

  it("round-trips the feed through localStorage", () => {
    const first = renderHook(() => useNotify(), { wrapper });
    act(() =>
      first.result.current.notify({ level: "error", title: "Persisted" }),
    );
    first.unmount();

    // A fresh provider hydrates the same feed from localStorage on mount.
    const second = renderHook(() => useNotify(), { wrapper });
    expect(second.result.current.entries).toHaveLength(1);
    expect(second.result.current.entries[0].title).toBe("Persisted");
  });

  it("persists an optional href (deep-link) on the entry", () => {
    const { result } = renderHook(() => useNotify(), { wrapper });
    act(() =>
      result.current.notify({
        level: "success",
        title: "Task finished",
        href: "/runs/abc",
      }),
    );
    expect(result.current.entries[0].href).toBe("/runs/abc");
    // href round-trips through localStorage too.
    const reload = renderHook(() => useNotify(), { wrapper });
    expect(reload.result.current.entries[0].href).toBe("/runs/abc");
  });

  it("markRead marks a single entry read without clearing the rest", () => {
    const { result } = renderHook(() => useNotify(), { wrapper });
    act(() => result.current.notify({ level: "success", title: "A" }));
    act(() => result.current.notify({ level: "success", title: "B" }));
    const target = result.current.entries[0].id; // newest ("B")
    act(() => result.current.markRead(target));
    expect(result.current.unreadCount).toBe(1);
    expect(result.current.entries.find((e) => e.id === target)?.read).toBe(
      true,
    );
    expect(result.current.entries.find((e) => e.title === "A")?.read).toBe(
      false,
    );
  });

  it("R9-050: notifyLoading surfaces a sonner loading toast + returns its id, without touching the bell", () => {
    const { result } = renderHook(() => useNotify(), { wrapper });

    let toastId: string | number = "";
    act(() => {
      toastId = result.current.notifyLoading("Creating your file…");
    });

    expect(toastFns.loading).toHaveBeenCalledWith(
      "Creating your file…",
      undefined,
    );
    expect(toastId).toBe("auto-id-1"); // the id sonner assigned
    expect(result.current.entries).toHaveLength(0); // no outcome yet — nothing to persist
  });

  it("R9-050: notify({ id }) updates the SAME toast in place instead of stacking a new one", () => {
    const { result } = renderHook(() => useNotify(), { wrapper });

    let toastId: string | number = "";
    act(() => {
      toastId = result.current.notifyLoading("Creating your file…");
    });
    act(() =>
      result.current.notify({
        level: "success",
        title: "File created",
        id: toastId,
      }),
    );

    expect(toastFns.success).toHaveBeenCalledWith("File created", {
      id: toastId,
    });
    // The resolved outcome IS consequential — persists exactly once.
    expect(result.current.entries).toHaveLength(1);
    expect(result.current.entries[0].title).toBe("File created");
  });

  it("R9-435: another account on the same browser does not get the notices", () => {
    const { result } = renderHook(() => useNotify(), { wrapper });
    act(() =>
      result.current.notify({ level: "success", title: "Deleted My diary" }),
    );

    const other = renderHook(() => useNotify(), { wrapper: bellOf("user_b") });
    expect(other.result.current.entries).toEqual([]);
    act(() =>
      other.result.current.notify({ level: "success", title: "Mine now" }),
    );

    // The first account finds its own again, and nothing of the second.
    const back = renderHook(() => useNotify(), { wrapper });
    expect(back.result.current.entries.map((e) => e.title)).toEqual([
      "Deleted My diary",
    ]);
  });

  it("R9-435: the bell changes with the account when the page stays open", () => {
    let bell: ReturnType<typeof useNotify> | null = null;
    const Bell = () => {
      bell = useNotify();
      return null;
    };
    const page = (accountId: string | null) => (
      <NotificationProvider accountId={accountId}>
        <Bell />
      </NotificationProvider>
    );
    const { rerender } = render(page("user_a"));
    act(() => void bell?.notify({ level: "error", title: "Failed for A" }));
    expect(bell).toMatchObject({ unreadCount: 1 });
    rerender(page("user_b"));
    expect(bell).toMatchObject({ entries: [], unreadCount: 0 });
  });

  it("R9-435: without an account nothing is kept in the browser", () => {
    const { result } = renderHook(() => useNotify(), { wrapper: bellOf(null) });
    act(() => result.current.notify({ level: "error", title: "Failed" }));
    expect(result.current.entries).toHaveLength(1);
    expect(window.localStorage).toHaveLength(0);
  });

  it("R9-435: what all accounts used to share is removed and never shown", () => {
    window.localStorage.setItem(
      "open-persona:notifications",
      JSON.stringify([{ id: "1", title: "Whose is this?", level: "success" }]),
    );
    const { result } = renderHook(() => useNotify(), { wrapper });
    expect(result.current.entries).toEqual([]);
    expect(window.localStorage).toHaveLength(0);
  });

  it("throws when used outside a NotificationProvider", () => {
    function Bare() {
      useNotify();
      return null;
    }
    expect(() => render(<Bare />)).toThrow(/NotificationProvider/);
  });
});
