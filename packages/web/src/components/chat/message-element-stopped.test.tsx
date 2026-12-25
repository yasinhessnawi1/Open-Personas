/** TC0: how a stopped answer looks, live and read back from the saved row. */
import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import { persistedToView } from "@/lib/chat/reduce-chat-event";

const stopSwitch = vi.hoisted(() => ({ CHAT_STOP_ENABLED: true }));
vi.mock("@/lib/chat/stop-switch", () => stopSwitch);
vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));
vi.mock("@/auth", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));

import { MessageElement } from "./message-element";

const { stop } = messages.chat;
const TEXT = { kind: "text", delta: "The first half" };
const call = (name: string) => ({
  type: "tool_calling",
  data: { tool_calls: [{ name, args: {}, call_id: "c1" }] },
});

function show(status: string, events: Record<string, unknown>[]) {
  const content = events.includes(TEXT) ? TEXT.delta : "";
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <MessageElement
        message={persistedToView({
          id: "m1",
          role: "assistant",
          content,
          streaming_status: status,
          events,
        })}
        persona={{ id: "p1", name: "Ada" }}
      />
    </NextIntlClientProvider>,
  );
}

beforeEach(() => {
  stopSwitch.CHAT_STOP_ENABLED = true;
});

describe("MessageElement: a stopped answer", () => {
  it("keeps its text and says Stopped", () => {
    show("cancelled", [TEXT]);
    expect(screen.getByText(TEXT.delta)).toBeTruthy();
    expect(screen.getByText(stop.label)).toBeTruthy();
  });

  it("says Stopped when it had no text yet", () => {
    show("cancelled", []);
    expect(screen.getByText(stop.label)).toBeTruthy();
  });

  // web_search has only its card; code_execution also has a working state.
  it.each(["web_search", "code_execution"])(
    "an unfinished %s is no longer running, and is not said to be undone",
    (tool) => {
      const { container } = show("cancelled", [TEXT, call(tool)]);
      expect(screen.getByText(`Stopped while using ${tool}`)).toBeTruthy();
      expect(screen.getByText(stop.labelAfterTool)).toBeTruthy();
      expect(screen.queryByText(stop.label)).toBeNull();
      expect(screen.queryByText(`Using ${tool}…`)).toBeNull();
      expect(container.querySelector(".animate-pulse")).toBeNull();
      expect(screen.queryByRole("status")).toBeNull();
    },
  );

  it.each(["complete", "error", "interrupted"])(
    "a turn that ended %s is not marked",
    (status) => {
      const { container } = show(status, [TEXT]);
      expect(
        container.querySelector('[data-slot="message-stopped"]'),
      ).toBeNull();
    },
  );

  it("with the switch off, shows what it shows today", () => {
    stopSwitch.CHAT_STOP_ENABLED = false;
    const { container } = show("cancelled", [TEXT, call("web_search")]);
    expect(container.querySelector('[data-slot="message-stopped"]')).toBeNull();
    expect(screen.getByText("Using web_search…")).toBeTruthy();
  });
});
