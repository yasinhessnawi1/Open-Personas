import { describe, expect, it, vi } from "vitest";
import { createChannelRouter, parseCursor } from "@/lib/me-events-router";
import type { RawSSEEvent } from "@/lib/sse";

function ready(epoch: string, seq: number): RawSSEEvent {
  return {
    event: "ready",
    data: JSON.stringify({ v: 1, type: "ready", epoch, latest_seq: seq }),
  };
}
function resync(
  epoch: string,
  seq: number,
  reason = "epoch_changed",
): RawSSEEvent {
  return {
    event: "resync",
    data: JSON.stringify({
      v: 1,
      type: "resync",
      epoch,
      latest_seq: seq,
      reason,
    }),
  };
}
function notif(id: string, kind = "run_terminal", ref = "r1"): RawSSEEvent {
  return {
    event: "notification.created",
    id,
    data: JSON.stringify({
      v: 1,
      type: "notification.created",
      kind,
      ref_id: ref,
    }),
  };
}

describe("parseCursor", () => {
  it("splits on the last colon", () => {
    expect(parseCursor("9f3ac1:42")).toEqual({ epoch: "9f3ac1", seq: 42 });
  });
  it("rejects malformed ids", () => {
    expect(parseCursor(undefined)).toBeNull();
    expect(parseCursor("nocolon")).toBeNull();
    expect(parseCursor("epoch:notanint")).toBeNull();
    expect(parseCursor(":5")).toBeNull();
  });
});

describe("createChannelRouter", () => {
  it("ready sets the resume baseline without dispatching", () => {
    const dispatch = vi.fn();
    const r = createChannelRouter(dispatch);
    r.handle(ready("e1", 7));
    expect(dispatch).not.toHaveBeenCalled();
    expect(r.lastEventId()).toBe("e1:7");
  });

  it("dispatches a data event and advances the cursor", () => {
    const dispatch = vi.fn();
    const r = createChannelRouter(dispatch);
    r.handle(ready("e1", 0));
    r.handle(notif("e1:1"));
    expect(dispatch).toHaveBeenCalledWith("notification.created", {
      v: 1,
      type: "notification.created",
      kind: "run_terminal",
      ref_id: "r1",
    });
    expect(r.lastEventId()).toBe("e1:1");
  });

  it("dedupes a replayed/duplicate frame by id (A11-D-4)", () => {
    const dispatch = vi.fn();
    const r = createChannelRouter(dispatch);
    r.handle(ready("e1", 0));
    r.handle(notif("e1:1"));
    r.handle(notif("e1:1")); // same id — a replay overlap
    r.handle(notif("e1:1")); // still duplicate
    expect(dispatch).toHaveBeenCalledTimes(1);
  });

  it("accepts a strictly-newer seq, drops an older one", () => {
    const dispatch = vi.fn();
    const r = createChannelRouter(dispatch);
    r.handle(ready("e1", 5));
    r.handle(notif("e1:5")); // == baseline → duplicate, dropped
    r.handle(notif("e1:6")); // newer → dispatched
    r.handle(notif("e1:4")); // older → dropped
    expect(dispatch).toHaveBeenCalledTimes(1);
    expect(r.lastEventId()).toBe("e1:6");
  });

  it("resync dispatches a full-refetch signal and re-baselines", () => {
    const dispatch = vi.fn();
    const r = createChannelRouter(dispatch);
    r.handle(ready("e1", 3));
    r.handle(resync("e2", 0)); // a new epoch (server restarted)
    expect(dispatch).toHaveBeenCalledWith("resync", {});
    expect(r.lastEventId()).toBe("e2:0");
    // After a resync to a new epoch, a same-seq frame from the NEW epoch is fresh.
    r.handle(notif("e2:1"));
    expect(dispatch).toHaveBeenCalledWith(
      "notification.created",
      expect.objectContaining({ kind: "run_terminal" }),
    );
  });

  it("ignores unknown event names (heartbeats / future types)", () => {
    const dispatch = vi.fn();
    const r = createChannelRouter(dispatch);
    r.handle(ready("e1", 0));
    r.handle({ event: "something.new", id: "e1:1", data: "{}" });
    expect(dispatch).not.toHaveBeenCalled();
  });

  it("routes sidebar.changed as a data event, deduped by id (R9-012)", () => {
    const dispatch = vi.fn();
    const r = createChannelRouter(dispatch);
    r.handle(ready("e1", 0));
    const frame: RawSSEEvent = {
      event: "sidebar.changed",
      id: "e1:1",
      data: JSON.stringify({
        v: 1,
        type: "sidebar.changed",
        reason: "persona.created",
      }),
    };
    r.handle(frame);
    expect(dispatch).toHaveBeenCalledWith(
      "sidebar.changed",
      expect.objectContaining({ reason: "persona.created" }),
    );
    // A reconnect replay of the same frame never fires twice (A11-D-4).
    r.handle(frame);
    expect(dispatch).toHaveBeenCalledTimes(1);
    expect(r.lastEventId()).toBe("e1:1");
  });
});

describe("file.version (Spec FV0 T14)", () => {
  function fileVersion(id: string, version = 2): RawSSEEvent {
    return {
      event: "file.version",
      id,
      data: JSON.stringify({
        v: 1,
        type: "file.version",
        file_id: "f1",
        version,
        persona_id: "p1",
        conversation_id: "c1",
      }),
    };
  }

  it("is admitted as a data event and dispatched with its payload", () => {
    const dispatch = vi.fn();
    const r = createChannelRouter(dispatch);
    r.handle(ready("e1", 0));
    r.handle(fileVersion("e1:1"));
    expect(dispatch).toHaveBeenCalledOnce();
    expect(dispatch).toHaveBeenCalledWith("file.version", {
      v: 1,
      type: "file.version",
      file_id: "f1",
      version: 2,
      persona_id: "p1",
      conversation_id: "c1",
    });
    expect(r.lastEventId()).toBe("e1:1");
  });

  it("is deduped by id like every data event", () => {
    const dispatch = vi.fn();
    const r = createChannelRouter(dispatch);
    r.handle(ready("e1", 0));
    r.handle(fileVersion("e1:1"));
    r.handle(fileVersion("e1:1")); // a replay of the same frame
    expect(dispatch).toHaveBeenCalledOnce();
  });
});
