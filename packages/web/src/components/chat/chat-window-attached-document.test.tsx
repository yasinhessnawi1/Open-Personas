/**
 * <ChatWindow> with a PDF whose pages are partly scans: the person sees which pages the
 * persona has not read, on the chip in the composer and on the one in the sent message.
 *
 * The attachment hook is mocked, so the window is driven straight from what the upload
 * answers; `useChat` is mocked to put the sent message in the conversation.
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { AttachedDoc } from "@/lib/hooks/use-chat";
import type { DocumentRef } from "@/lib/upload";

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
vi.mock("./composer/use-attach-non-click", () => ({
  useDragTarget: () => {},
  usePasteImage: () => {},
}));
vi.mock("./composer/attach-control", () => ({
  ComposerAttachControl: () => null,
}));
vi.mock("./file-renderer-panel", () => ({ FileRendererPanel: () => null }));
vi.mock("./mic-dictation", () => ({ MicDictation: () => null }));
vi.mock("@/components/profile/sensitive-data-consent-gate", () => ({
  useSensitiveDataReady: () => true,
}));

const upload = vi.hoisted(() => ({
  answered: (_document: DocumentRef): void => {},
}));

vi.mock("./composer/use-composer-attachments", () => ({
  useComposerAttachments: (options: {
    onDocumentAttached: (document: DocumentRef) => void;
  }) => {
    upload.answered = options.onDocumentAttached;
    return {
      attachedImages: [],
      attachImage: vi.fn(),
      removeImage: vi.fn(),
      clearImages: vi.fn(),
      uploadDocumentFile: vi.fn(),
    };
  },
}));

const chat = vi.hoisted(() => ({ messages: [] as unknown[] }));

vi.mock("@/lib/hooks/use-chat", () => ({
  useChat: () => ({
    messages: chat.messages,
    streaming: false,
    error: false,
    turnError: null,
    send: (content: string, _images: unknown, documents: AttachedDoc[]) => {
      chat.messages = [{ id: "u1", role: "user", content, documents }];
    },
    reload: vi.fn(),
    reattach: vi.fn(),
    respondToProactive: vi.fn(),
    regenerate: vi.fn(),
    editAndRerun: vi.fn(),
  }),
}));

import { ChatWindow } from "./chat-window";

it("names the pages that were not read, before and after the message is sent", () => {
  const { container } = render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <ChatWindow
        conversationId="conv_1"
        persona={{ id: "p1", name: "Ada" }}
        initialMessages={[]}
      />
    </NextIntlClientProvider>,
  );
  const textOf = (slot: string) =>
    container.querySelector(`[data-slot="${slot}"]`)?.textContent;

  act(() =>
    upload.answered({
      doc_ref: "lease-1",
      filename: "lease.pdf",
      title: "lease.pdf",
      format: "pdf",
      workspace_path: "p1/conversations/conv_1/documents/lease-1.pdf",
      strategy: "whole_inject",
      token_count: 100,
      page_count: 5,
      text_stored: true,
      text_partial: false,
      index_state: "not_needed" as const,
      pages_without_text: "2, 4-5",
    }),
  );
  expect(textOf("composer-attachments")).toContain(
    "Pages with little or no text: 2, 4-5",
  );

  const box = screen.getByRole("textbox");
  fireEvent.change(box, { target: { value: "What does it say?" } });
  fireEvent.keyDown(box, { key: "Enter" });

  expect(textOf("composer-attachments")).toBeUndefined();
  expect(textOf("message-documents")).toContain(
    "Pages with little or no text: 2, 4-5",
  );
});
