/**
 * Spec FV0 T14 (D-FV0-21): a `file.version` event fires the existing Files-panel
 * refetch once per event, as does `resync` (events were lost), and reads nothing from the payload.
 */

import { render } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { MeEventHandler } from "@/components/providers/me-events-provider";
import { FileVersionRefresh } from "./file-version-refresh";

const handlers = new Map<string, MeEventHandler[]>();
vi.mock("@/components/providers/me-events-provider", () => ({
  useMeEvent: (type: string, handler: MeEventHandler) => {
    const list = handlers.get(type) ?? [];
    list.push(handler);
    handlers.set(type, list);
  },
}));

const notify = vi.fn();
vi.mock("@/lib/hooks/use-conversation-artifacts", () => ({
  notifyConversationFilesChanged: () => notify(),
}));

function fire(type: string, data: Record<string, unknown> = {}) {
  for (const h of handlers.get(type) ?? []) h(data);
}

const EVENT = {
  v: 1,
  type: "file.version",
  file_id: "f1",
  version: 2,
  persona_id: "p1",
  conversation_id: "c1",
};

beforeEach(() => {
  handlers.clear();
  notify.mockClear();
});

describe("FileVersionRefresh", () => {
  it("subscribes to file.version and resync only", () => {
    render(<FileVersionRefresh />);
    expect([...handlers.keys()]).toEqual(["file.version", "resync"]);
  });

  it("refetches the Files panel when the channel lost events", () => {
    render(<FileVersionRefresh />);
    fire("resync");
    expect(notify).toHaveBeenCalledOnce();
  });

  it("refetches the Files panel once per event", () => {
    render(<FileVersionRefresh />);
    fire("file.version", EVENT);
    expect(notify).toHaveBeenCalledOnce();
    fire("file.version", { ...EVENT, version: 3 });
    expect(notify).toHaveBeenCalledTimes(2);
  });

  it("refetches whatever the payload holds (it is never trusted)", () => {
    render(<FileVersionRefresh />);
    fire("file.version", {});
    expect(notify).toHaveBeenCalledOnce();
  });
});
