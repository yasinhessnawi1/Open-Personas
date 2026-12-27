/**
 * R9-316 / ASK-50: <ChatWindow> after a turn's stream ended with an `error`
 * frame, and (R9-429) after a message that could not be sent.
 *
 * A delivered-but-unsaved turn (`turn_unsaved`) keeps its streamed reply, shows
 * the delivered notice under it, and offers no Retry on that reply: a retry is
 * a new turn and would be charged again. Any other failure (`turn_failed`)
 * keeps the generic error line and the Retry. `useChat` is mocked so the window
 * is driven straight from the hook's state.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { TurnError } from "@/lib/chat/turn-error";
import type { ChatMessageView } from "./message-element";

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

interface ChatState {
  error: boolean;
  turnError: TurnError | null;
  /** What could not be sent, under the saved turn. */
  unsent?: ChatMessageView[];
  /** The saved outcome of the answer. */
  outcome?: string;
}

const chatState: ChatState = { error: false, turnError: null };
const regenerate = vi.fn();
const editAndRerun = vi.fn();

vi.mock("@/lib/hooks/use-chat", () => ({
  useChat: () => ({
    messages: [
      { id: "u1", role: "user", content: "hello" },
      {
        id: "m1",
        role: "assistant",
        content: "the whole answer",
        turnOutcome: chatState.outcome,
      },
      ...(chatState.unsent ?? []),
    ],
    streaming: false,
    error: chatState.error,
    turnError: chatState.turnError,
    send: vi.fn(),
    reload: vi.fn(),
    reattach: vi.fn(),
    respondToProactive: vi.fn(),
    regenerate,
    editAndRerun,
  }),
}));

import { ChatWindow } from "./chat-window";

const UNSAVED_MESSAGE =
  "The answer above was delivered, but it could not be saved to this conversation, so there is no need to send it again.";

function renderWindow(state: ChatState) {
  Object.assign(chatState, { unsent: undefined, outcome: undefined }, state);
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

describe("ChatWindow: a message that could not be sent (R9-429)", () => {
  beforeEach(() => vi.clearAllMocks());

  const unsent = {};
  const failed: ChatState = {
    error: true,
    turnError: null,
    unsent: [
      { id: "own-q", role: "user", content: "typed", unsent },
      { id: "own-a", role: "assistant", content: "", unsent },
    ],
  };

  it("is marked, and has a Retry of its own", () => {
    const { container } = renderWindow(failed);

    expect(screen.getByText(messages.chat.unsent)).toBeTruthy();
    // Its empty answer is not shown as a card of its own.
    expect(container.querySelectorAll('[data-role="persona"]')).toHaveLength(1);
    const retries = screen.getAllByRole("button", {
      name: messages.chat.actions.retry,
    });
    for (const retry of retries) fireEvent.click(retry);
    expect(regenerate.mock.calls).toEqual([["m1"], ["own-q"]]);
  });

  it("is not called failed while it is being sent", () => {
    const [question, reply] = failed.unsent ?? [];
    renderWindow({
      ...failed,
      unsent: [{ ...question, looking: true }, reply],
    });
    expect(screen.queryByText(messages.chat.unsent)).toBeNull();
    const label = screen.getByText(messages.chat.sending);
    expect(label.className).not.toContain("destructive");
  });

  it("brings no Retry back on an answer that was delivered", () => {
    renderWindow({ ...failed, outcome: "turn_unsaved" });
    fireEvent.click(retryButton() as HTMLElement);
    expect(regenerate.mock.calls).toEqual([["own-q"]]);
  });

  it("has an Edit of its own, which hands over the new words", () => {
    renderWindow(failed);

    const { edit, editSave } = messages.chat.actions;
    const edits = screen.getAllByRole("button", { name: edit });
    expect(edits).toHaveLength(2);
    fireEvent.click(edits[1]);
    fireEvent.change(screen.getByRole("textbox", { name: edit }), {
      target: { value: "typed better" },
    });
    fireEvent.click(screen.getByRole("button", { name: editSave }));
    expect(editAndRerun).toHaveBeenCalledWith("own-q", "typed better");
  });
});

describe("ChatWindow: a question the persona asked (R9-441)", () => {
  const question: ChatMessageView = {
    id: "m2",
    role: "assistant",
    content: "",
    proactive: {
      question: "Enable web search?",
      options: [{ label: "Enable it and retry", description: "" }],
      allowFreeForm: false,
    },
  };
  const calm = { error: false, turnError: null };

  it("keeps its buttons while it waits", () => {
    renderWindow({
      ...calm,
      unsent: [
        question,
        { id: "m3", role: "assistant", content: "By the way" },
      ],
    });
    expect(screen.getByText("Enable web search?")).toBeTruthy();
  });

  it("has none once the person wrote on", () => {
    renderWindow({
      ...calm,
      unsent: [question, { id: "u2", role: "user", content: "never mind" }],
    });
    expect(screen.queryByText("Enable web search?")).toBeNull();
  });
});
