/**
 * TC0: the composer's Stop button. `useChat` is mocked so the window is driven
 * straight from the hook's state, and the switch so both settings are covered.
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";

const notify = vi.hoisted(() => vi.fn());
const stopSwitch = vi.hoisted(() => ({ CHAT_STOP_ENABLED: true }));
const chat = vi.hoisted(() => ({
  streaming: false,
  stopping: false,
  stop: vi.fn(),
  send: vi.fn(),
}));

vi.mock("@/lib/chat/stop-switch", () => stopSwitch);
vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));
vi.mock("@/auth", () => ({
  useAccount: () => ({
    name: "Tester",
    email: null,
    imageUrl: null,
    available: true,
  }),
  useAuth: () => ({ getToken: () => Promise.resolve("test-token") }),
}));
vi.mock("@/lib/voice/tts", () => ({ fetchPersonaTts: vi.fn() }));
vi.mock("@/components/providers/me-events-provider", () => ({
  useMeEvent: () => {},
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify }),
}));
vi.mock("@/lib/hooks/use-conversation-documents", () => ({
  useConversationDocuments: () => ({
    documents: [],
    addOptimistic: vi.fn(),
    removeOptimistic: vi.fn(),
    refresh: vi.fn(),
  }),
}));
vi.mock("@/lib/hooks/use-turn-into-file", () => ({
  useTurnIntoFile: () => vi.fn(),
}));
vi.mock("./composer/use-composer-attachments", () => ({
  useComposerAttachments: () => ({
    attachedImages: [],
    attachImage: vi.fn(),
    removeImage: vi.fn(),
    clearImages: vi.fn(),
    uploadDocumentFile: vi.fn(),
  }),
}));
vi.mock("./composer/use-attach-non-click", () => ({
  useDragTarget: () => {},
  usePasteImage: () => {},
}));
vi.mock("./composer/attach-control", () => ({
  ComposerAttachControl: () => null,
}));
vi.mock("./file-renderer-panel", () => ({ FileRendererPanel: () => null }));
vi.mock("./mic-dictation", () => ({ MicDictation: () => null }));
vi.mock("@/lib/hooks/use-chat", () => ({
  useChat: () => ({
    messages: [
      { id: "u1", role: "user", content: "hello" },
      { id: "m1", role: "assistant", content: "so far" },
    ],
    error: false,
    turnError: null,
    reload: vi.fn(),
    reattach: vi.fn(),
    respondToProactive: vi.fn(),
    regenerate: vi.fn(),
    editAndRerun: vi.fn(),
    ...chat,
  }),
}));

import { ChatWindow } from "./chat-window";

function renderWindow() {
  return render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <ChatWindow
        conversationId="conv_1"
        persona={{ id: "p1", name: "Ada" }}
        initialMessages={[]}
      />
    </NextIntlClientProvider>,
  );
}

const button = (name: string) => screen.queryByRole("button", { name });
const { send, stop } = messages.chat;

beforeEach(() => {
  stopSwitch.CHAT_STOP_ENABLED = true;
  chat.streaming = false;
  chat.stopping = false;
  chat.stop.mockReset().mockResolvedValue(true);
  chat.send.mockReset();
  notify.mockReset();
});

describe("ChatWindow: Stop", () => {
  it("with the switch off, a streaming answer keeps the disabled Send", () => {
    stopSwitch.CHAT_STOP_ENABLED = false;
    chat.streaming = true;
    renderWindow();
    expect(button(stop.button)).toBeNull();
    expect(button(send)).toHaveProperty("disabled", true);
  });

  it("shows Send and no Stop while nothing streams", () => {
    renderWindow();
    expect(button(stop.button)).toBeNull();
    expect(button(send)).not.toBeNull();
  });

  it("stops the streaming answer and returns the focus to the text box", async () => {
    chat.streaming = true;
    renderWindow();
    expect(button(send)).toBeNull();
    const stopButton = button(stop.button) as HTMLElement;
    stopButton.focus();
    await act(async () => {
      fireEvent.click(stopButton);
    });
    expect(chat.stop).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(screen.getByRole("textbox"));
    expect(notify).not.toHaveBeenCalled();
  });

  it("ignores the second click of a double click on Send", () => {
    chat.streaming = true;
    renderWindow();
    fireEvent.click(button(stop.button) as HTMLElement, { detail: 2 });
    expect(chat.stop).not.toHaveBeenCalled();
  });

  it("says so when the answer could not be stopped", async () => {
    chat.streaming = true;
    chat.stop.mockResolvedValue(false);
    renderWindow();
    await act(async () => {
      fireEvent.click(button(stop.button) as HTMLElement);
    });
    expect(notify).toHaveBeenCalledWith({
      level: "error",
      title: stop.failed,
      persist: false,
    });
  });

  it("sends nothing until the stopped answer has settled", () => {
    chat.stopping = true;
    renderWindow();
    expect(button(stop.stopping)).toHaveProperty("disabled", true);
    const box = screen.getByRole("textbox");
    fireEvent.change(box, { target: { value: "do this instead" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(chat.send).not.toHaveBeenCalled();
    // The text is kept, not lost.
    expect(box).toHaveProperty("value", "do this instead");
  });
});
