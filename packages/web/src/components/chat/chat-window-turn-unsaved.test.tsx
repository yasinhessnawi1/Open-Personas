/**
 * R9-316 / ASK-50: <ChatWindow> after a turn's stream ended with an `error`
 * frame.
 *
 * A delivered-but-unsaved turn (`turn_unsaved`) keeps its streamed reply, shows
 * the delivered notice under it, and offers no Retry on that reply: a retry is
 * a new turn and would be charged again. Any other failure (`turn_failed`)
 * keeps the generic error line and the Retry. `useChat` is mocked so the window
 * is driven straight from the hook's state.
 */
import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { TurnError } from "@/lib/chat/turn-error";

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

interface ChatState {
  error: boolean;
  turnError: TurnError | null;
}

const chatState: ChatState = { error: false, turnError: null };

vi.mock("@/lib/hooks/use-chat", () => ({
  useChat: () => ({
    messages: [
      { id: "u1", role: "user", content: "hello" },
      { id: "m1", role: "assistant", content: "the whole answer" },
    ],
    streaming: false,
    error: chatState.error,
    turnError: chatState.turnError,
    send: vi.fn(),
    reload: vi.fn(),
    reattach: vi.fn(),
    respondToProactive: vi.fn(),
    regenerate: vi.fn(),
    editAndRerun: vi.fn(),
  }),
}));

import { ChatWindow } from "./chat-window";

const UNSAVED_MESSAGE =
  "The answer above was delivered, but it could not be saved to this conversation, so there is no need to send it again.";

function renderWindow(state: ChatState) {
  chatState.error = state.error;
  chatState.turnError = state.turnError;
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

function retryButton(): HTMLElement | null {
  return screen.queryByRole("button", { name: messages.chat.actions.retry });
}

describe("ChatWindow: the turn_unsaved error frame", () => {
  beforeEach(() => {
    chatState.error = false;
    chatState.turnError = null;
  });

  it("keeps the reply, shows the delivered notice and hides Retry", () => {
    renderWindow({
      error: true,
      turnError: {
        code: "turn_unsaved",
        message: UNSAVED_MESSAGE,
        userFacing: true,
      },
    });

    expect(screen.getByText("the whole answer")).toBeTruthy();
    expect(screen.getByText(UNSAVED_MESSAGE)).toBeTruthy();
    expect(screen.queryByText(messages.chat.error)).toBeNull();
    expect(retryButton()).toBeNull();
  });

  it("an ordinary failure keeps the generic line and the Retry", () => {
    renderWindow({
      error: true,
      turnError: { code: "turn_failed", message: "boom", userFacing: false },
    });

    expect(screen.getByText(messages.chat.error)).toBeTruthy();
    expect(screen.queryByText(UNSAVED_MESSAGE)).toBeNull();
    expect(retryButton()).not.toBeNull();
  });

  it("a clean conversation shows no error line and keeps the Retry", () => {
    renderWindow({ error: false, turnError: null });

    expect(screen.queryByText(messages.chat.error)).toBeNull();
    expect(retryButton()).not.toBeNull();
  });
});
