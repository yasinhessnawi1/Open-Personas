/**
 * <ChatWindow> says how much of an attached document the persona can search: on the chip
 * in the composer and on the one in the sent message, from the conversation's document
 * list, and it follows that list as the background index moves on.
 */
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { beforeEach, describe, expect, it, vi } from "vitest";
import messages from "@/i18n/messages/en.json";
import type { AttachedDoc } from "@/lib/hooks/use-chat";
import type { DocumentRef } from "@/lib/upload";

const auth = vi.hoisted(() => ({
  getToken: () => Promise.resolve("test-token"),
}));
vi.mock("@clerk/nextjs", () => ({ useAuth: () => auth }));
vi.mock("@/auth", () => ({
  useAccount: () => ({
    name: "Tester",
    email: null,
    imageUrl: null,
    available: true,
  }),
  useAuth: () => auth,
}));
vi.mock("@/lib/voice/tts", () => ({ fetchPersonaTts: vi.fn() }));
const channel = vi.hoisted(() => ({
  latest: new Map<string, (data: Record<string, unknown>) => void>(),
}));
vi.mock("@/components/providers/me-events-provider", () => ({
  useMeEvent: (
    type: string,
    handler: (data: Record<string, unknown>) => void,
  ) => {
    channel.latest.set(type, handler);
  },
}));
vi.mock("@/components/providers/notification-provider", () => ({
  useNotify: () => ({ notify: vi.fn() }),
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

const LEASE: DocumentRef = {
  doc_ref: "lease-1",
  filename: "lease.pdf",
  title: "lease.pdf",
  format: "pdf",
  workspace_path: "p1/conversations/conv_1/documents/lease-1.pdf",
  strategy: "retrieval",
  token_count: 90_000,
  page_count: 200,
  text_stored: true,
  text_partial: false,
  index_state: "pending",
};

let onServer: DocumentRef[] = [];

beforeEach(() => {
  chat.messages = [];
  onServer = [];
  globalThis.fetch = vi.fn(
    async () =>
      new Response(JSON.stringify(onServer), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
  ) as unknown as typeof fetch;
});

async function attachLease() {
  const { container } = render(
    <NextIntlClientProvider locale="en" messages={messages}>
      <ChatWindow
        conversationId="conv_1"
        persona={{ id: "p1", name: "Ada" }}
        initialMessages={[]}
      />
    </NextIntlClientProvider>,
  );
  await act(async () => {});
  onServer = [LEASE];
  await act(async () => upload.answered(LEASE));
  return (slot: string) =>
    container.querySelector(`[data-slot="${slot}"]`)?.textContent;
}

function sendMessage() {
  const box = screen.getByRole("textbox");
  fireEvent.change(box, { target: { value: "What does it say?" } });
  fireEvent.keyDown(box, { key: "Enter" });
}

async function indexed(change: Partial<DocumentRef>) {
  onServer = [{ ...LEASE, ...change }];
  await act(async () =>
    channel.latest.get("sidebar.changed")?.({ reason: "document.indexed" }),
  );
}

const STATE = messages.chat.composer.documents.state;

describe("the state of an attached document", () => {
  it("is on the composer chip, and follows the background index", async () => {
    const textOf = await attachLease();
    expect(textOf("composer-attachments")).toContain(STATE.indexing);

    await indexed({ index_state: "failed" });
    await waitFor(() =>
      expect(textOf("composer-attachments")).toContain(STATE.failed),
    );
    expect(textOf("composer-attachments")).not.toContain(STATE.indexing);
  });

  it("is on the chip of the sent message, and follows the background index", async () => {
    const textOf = await attachLease();
    sendMessage();
    expect(textOf("message-documents")).toContain(STATE.indexing);

    await indexed({ index_state: "partial" });
    await waitFor(() =>
      expect(textOf("message-documents")).toContain(STATE.partial),
    );

    await indexed({ index_state: "ready" });
    await waitFor(() =>
      expect(textOf("message-documents")).not.toContain(STATE.partial),
    );
    expect(textOf("message-documents")).toContain("lease.pdf");
  });

  it("says that only part of the text was read", async () => {
    const textOf = await attachLease();
    await indexed({ index_state: "ready", text_partial: true });
    await waitFor(() =>
      expect(textOf("composer-attachments")).toContain(STATE.partlyRead),
    );
  });
});
