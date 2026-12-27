/**
 * D-OWNER-12-10-b ruling 8: <ChatWindow> sends nothing before the sensitive-data answer is
 * known.
 *
 * The app shell's gate says whether the answer is known (`useSensitiveDataReady`). While it
 * is not (the profile read is pending, or the question is open), the send button is disabled
 * and Enter sends nothing; once it is, the same message goes. Mocked here so the window is
 * driven straight from the gate's answer; the gate has its own suite.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";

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
  useNotify: () => ({ notify: vi.fn() }),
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

const gate = vi.hoisted(() => ({ ready: false }));

vi.mock("@/components/profile/sensitive-data-consent-gate", () => ({
  useSensitiveDataReady: () => gate.ready,
}));

const send = vi.fn();

vi.mock("@/lib/hooks/use-chat", () => ({
  useChat: () => ({
    messages: [],
    streaming: false,
    error: false,
    turnError: null,
    send,
    reload: vi.fn(),
    reattach: vi.fn(),
    respondToProactive: vi.fn(),
    regenerate: vi.fn(),
    editAndRerun: vi.fn(),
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

function typeAndPressEnter(text: string) {
  const box = screen.getByRole("textbox");
  fireEvent.change(box, { target: { value: text } });
  fireEvent.keyDown(box, { key: "Enter" });
}

function sendButton(): HTMLButtonElement {
  return screen.getByRole("button", {
    name: messages.chat.send,
  }) as HTMLButtonElement;
}

describe("ChatWindow: the sensitive-data answer comes first", () => {
  beforeEach(() => {
    send.mockReset();
  });

  it("sends nothing while the answer is not known", () => {
    gate.ready = false;
    renderWindow();

    typeAndPressEnter("I have been feeling low");

    expect(sendButton().disabled).toBe(true);
    expect(send).not.toHaveBeenCalled();
  });

  it("sends once the answer is known", () => {
    gate.ready = true;
    renderWindow();

    typeAndPressEnter("hello");

    expect(send).toHaveBeenCalledTimes(1);
    expect(send.mock.calls[0][0]).toBe("hello");
  });
});
