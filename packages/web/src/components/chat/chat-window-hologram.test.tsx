/** Spec HG0: where the hologram stands in a chat, and what it is told. */
import { render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, expect, it, vi } from "vitest";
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

vi.mock("@/components/hologram/persona-hologram", () => ({
  PersonaHologram: (props: Record<string, unknown>) => (
    <p>{`${props.label} ${props.personaId} ${props.state}`}</p>
  ),
}));

const chat = { messages: [] as unknown[], streaming: false };
vi.mock("@/lib/hooks/use-chat", () => ({
  useChat: () => ({
    ...chat,
    error: false,
    turnError: null,
    send: vi.fn(),
    reload: vi.fn(),
    reattach: vi.fn(),
    respondToProactive: vi.fn(),
    regenerate: vi.fn(),
    editAndRerun: vi.fn(),
  }),
}));

import { ChatWindow } from "./chat-window";

afterEach(() => vi.unstubAllGlobals());

const page = () => (
  <NextIntlClientProvider locale="en" messages={messages}>
    <ChatWindow
      conversationId="conv_1"
      persona={{ id: "p1", name: "Ada" }}
      hologram={{ figure: "robot" }}
      initialMessages={[]}
    />
  </NextIntlClientProvider>
);
const holograms = () =>
  screen.queryAllByText(/Hologram of Ada/).map((p) => p.textContent);

function open(wide: boolean, now: typeof chat) {
  Object.assign(chat, now);
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: wide && query.includes("min-width"),
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  const { rerender } = render(page());
  return {
    shown: holograms(),
    later(next: typeof chat) {
      Object.assign(chat, next);
      rerender(page());
      return holograms();
    },
  };
}
const question = { id: "u1", role: "user", content: "hello" };
const reply = { id: "m1", role: "assistant", content: "Hi there" };

it("stands beside a wide chat and speaks with the reply", () => {
  const { later } = open(true, { messages: [question], streaming: true });
  expect(later({ messages: [question, reply], streaming: true })).toEqual([
    "Hologram of Ada p1 speaking",
  ]);
});

it("thinks until the first words", () => {
  expect(open(true, { messages: [question], streaming: true }).shown).toEqual([
    "Hologram of Ada p1 thinking",
  ]);
});

it("greets once in an empty chat, and leaves a narrow one to the words", () => {
  const empty = { messages: [], streaming: false };
  expect(open(false, empty).shown).toEqual(["Hologram of Ada p1 listening"]);
  document.body.innerHTML = "";
  expect(open(true, empty).shown).toHaveLength(1);
  document.body.innerHTML = "";
  expect(
    open(false, { messages: [question, reply], streaming: true }).shown,
  ).toEqual([]);
});
